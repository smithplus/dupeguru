# Created By: Virgil Dupras
# Created On: 2007/02/25
# Copyright 2015 Hardcoded Software (http://www.hardcoded.net)
#
# This software is licensed under the "GPLv3" License as described in the "LICENSE" file,
# which should be included with this package. The terms are also available at
# http://www.gnu.org/licenses/gpl-3.0.html

import logging
import multiprocessing
from itertools import combinations

from hscommon.util import extract, iterconsume
from hscommon.trans import tr
from hscommon.jobprogress import job

from core.engine import Match
from core.pe.block import avgdiff, DifferentBlockCountError, NoBlocksError
from core.pe.cache_sqlite import SqliteCache
from core.pe import fastblocks

# OPTIMIZATION NOTES:
# The bottleneck of the matching phase is CPU, which is why we use multiprocessing. However, another
# bottleneck that shows up when a lot of pictures are involved is Disk IO's because blocks
# constantly have to be read from disks by subprocesses. This problem is especially big on CPUs
# with a lot of cores. Therefore, we must minimize Disk IOs. The best way to achieve that is to
# separate the files to scan in "chunks" and it's by chunk that blocks are read in memory and
# compared to each other. Each file in a chunk has to be compared to each other, of course, but also
# to files in other chunks. So chunkifying doesn't save us any actual comparison, but the advantage
# is that instead of reading blocks from disk number_of_files**2 times, we read it
# number_of_files*number_of_chunks times.
# Determining the right chunk size is tricky, because if it's too big, too many blocks will be in
# memory at the same time and we might end up with memory trashing, which is awfully slow. So,
# because our *real* bottleneck is CPU, the chunk size must simply be enough so that the CPU isn't
# starved by Disk IOs.

MIN_ITERATIONS = 3
BLOCK_COUNT_PER_SIDE = 15
DEFAULT_CHUNK_SIZE = 1000
MIN_CHUNK_SIZE = 100

# Enough so that we're sure that the main thread will not wait after a result.get() call
# cpucount+1 should be enough to be sure that the spawned process will not wait after the results
# collection made by the main process.
try:
    RESULTS_QUEUE_LIMIT = multiprocessing.cpu_count() + 1
except Exception:
    # I had an IOError on app launch once. It seems to be a freak occurrence. In any case, we want
    # the app to launch, so let's just put an arbitrary value.
    logging.warning("Had problems to determine cpu count on launch.")
    RESULTS_QUEUE_LIMIT = 8


def get_cache(cache_path, readonly=False):
    return SqliteCache(cache_path, readonly=readonly)


def _analyze_sequentially(picture, match_rotated):
    """Original (Qt based, single process) way of computing blocks for ``picture``."""
    if match_rotated:
        return [picture.get_blocks(BLOCK_COUNT_PER_SIDE, orientation) for orientation in range(1, 9)]
    blocks = [[]] * 8
    blocks[max(picture.get_orientation() - 1, 0)] = picture.get_blocks(BLOCK_COUNT_PER_SIDE)
    return blocks


def get_worker_count(workers=None):
    if workers:
        return max(int(workers), 1)
    try:
        return max(multiprocessing.cpu_count(), 1)
    except Exception:
        return 1


def _apply_worker_result(picture, result):
    """Store what a worker learned about ``picture`` so the main process doesn't re-read it."""
    orientation = result.get("orientation") or 0
    try:
        picture._cached_orientation = orientation
    except AttributeError:
        pass
    dimensions = result.get("dimensions")
    if dimensions and dimensions[0] and dimensions[1]:
        if orientation in {5, 6, 7, 8}:
            dimensions = (dimensions[1], dimensions[0])
        try:
            picture.dimensions = tuple(dimensions)
        except AttributeError:
            pass


def prepare_pictures(
    pictures, cache_path, with_dimensions, match_rotated, j=job.nulljob, workers=None, fast_decode=True
):
    """Make sure every picture in ``pictures`` has its blocks in the cache.

    Blocks of pictures that aren't cached yet are computed in parallel by ``workers`` processes
    (all CPU cores by default) with :mod:`core.pe.fastblocks`. Only the main process writes in the
    cache. Pictures the fast path can't read fall back to the original Qt code, one by one.
    Returns the pictures for which there was no error getting blocks.
    """
    # The MemoryError handlers in there use logging without first caring about whether or not
    # there is enough memory left to carry on the operation because it is assumed that the
    # MemoryError happens when trying to read an image file, which is freed from memory by the
    # time that MemoryError is raised.
    cache = get_cache(cache_path)
    cache.purge_outdated()
    prepared = []  # only pictures for which there was no error getting blocks
    todo = []
    for picture in pictures:
        if not picture.path:
            # XXX Find the root cause of this. I've received reports of crashes where we had
            # "Analyzing picture at " (without a path) in the debug log. It was an iPhoto scan.
            logging.warning("We have a picture with a null path here")
            continue
        try:
            if picture.unicode_path not in cache or (
                match_rotated and any(block == [] for block in cache[picture.unicode_path])
            ):
                todo.append(picture)
            else:
                prepared.append(picture)
        except (OSError, KeyError):
            todo.append(picture)
    total = len(prepared) + len(todo)
    done = len(prepared)
    desc_format = tr("Analyzed %d/%d pictures")
    j.start_job(total, desc_format % (done, total))
    j.set_progress(done, desc_format % (done, total))
    if with_dimensions:
        # Pictures that are already cached still need their dimensions for matching.
        for picture in prepared:
            picture.dimensions  # pre-read dimensions

    worker_count = get_worker_count(workers)
    use_pool = fastblocks.AVAILABLE and fast_decode and worker_count > 1 and len(todo) > 1
    fallback = []
    pending = []

    def flush():
        cache.set_many(pending)
        pending.clear()

    try:
        if use_pool:
            by_path = {p.unicode_path: p for p in todo}
            args = [(p.unicode_path, BLOCK_COUNT_PER_SIDE, match_rotated, True) for p in todo]
            ctx = multiprocessing.get_context("spawn")
            pool = ctx.Pool(worker_count)
            try:
                for path, result, error in pool.imap_unordered(fastblocks.worker, args, chunksize=2):
                    picture = by_path[path]
                    if error is None:
                        _apply_worker_result(picture, result)
                        pending.append((path, result["blocks"], result["mtime"]))
                        prepared.append(picture)
                        if len(pending) >= 200:
                            flush()
                    else:
                        logging.info("Fast analysis failed for %s (%s), using the slow path", path, error)
                        fallback.append(picture)
                        continue
                    done += 1
                    j.set_progress(done, desc_format % (done, total))
            finally:
                pool.terminate()
                pool.join()
            flush()
        else:
            fallback = todo
        for picture in fallback:
            logging.debug("Analyzing picture at %s", picture.unicode_path)
            try:
                if with_dimensions:
                    picture.dimensions  # pre-read dimensions
                blocks = _analyze_sequentially(picture, match_rotated)
                cache[picture.unicode_path] = blocks
                prepared.append(picture)
            except MemoryError:
                logging.warning(
                    "Ran out of memory while reading %s of size %d",
                    picture.unicode_path,
                    picture.size,
                )
                if picture.size < 10 * 1024 * 1024:  # We're really running out of memory
                    raise
            except Exception as e:
                # Unreadable or not really a picture (decoders raise all kinds of errors, e.g.
                # LibRaw on a ".nef" that isn't a RAW file): skip it, never stop the whole scan.
                logging.warning("Couldn't analyze %s: %s", picture.unicode_path, e)
            done += 1
            j.set_progress(done, desc_format % (done, total))
    except MemoryError:
        logging.warning("Ran out of memory while preparing pictures")
    finally:
        flush()
        cache.close()
    j.set_progress(total, desc_format % (total, total))
    return prepared


def get_chunks(pictures):
    min_chunk_count = multiprocessing.cpu_count() * 2  # have enough chunks to feed all subprocesses
    chunk_count = len(pictures) // DEFAULT_CHUNK_SIZE
    chunk_count = max(min_chunk_count, chunk_count)
    chunk_size = (len(pictures) // chunk_count) + 1
    chunk_size = max(MIN_CHUNK_SIZE, chunk_size)
    logging.info(
        "Creating %d chunks with a chunk size of %d for %d pictures",
        chunk_count,
        chunk_size,
        len(pictures),
    )
    chunks = [pictures[i : i + chunk_size] for i in range(0, len(pictures), chunk_size)]
    return chunks


def get_match(first, second, percentage):
    if percentage < 0:
        percentage = 0
    return Match(first, second, percentage)


def pick_blocks(blocks_by_orientation, orientation_index):
    """Blocks to use for a picture when rotations aren't matched.

    When only one orientation was computed (the usual case), it's the right one. When all 8 were
    computed (cache filled by a "match rotated" scan), use the picture's own orientation.
    """
    filled = [i for i, blocks in enumerate(blocks_by_orientation) if blocks]
    if len(filled) == 1:
        return blocks_by_orientation[filled[0]]
    if orientation_index is None:
        orientation_index = 0
    return blocks_by_orientation[orientation_index]


def async_compare(ref_ids, other_ids, dbname, threshold, picinfo, match_rotated=False):
    # The list of ids in ref_ids have to be compared to the list of ids in other_ids. other_ids
    # can be None. In this case, ref_ids has to be compared with itself
    # picinfo is a dictionary {pic_id: (dimensions, is_ref, orientation_index)}
    cache = get_cache(dbname, readonly=True)
    limit = 100 - threshold
    ref_pairs = list(cache.get_multiple(ref_ids))  # (rowid, [b, b2, ..., b8])
    if other_ids is not None:
        other_pairs = list(cache.get_multiple(other_ids))
        comparisons_to_do = [(r, o) for r in ref_pairs for o in other_pairs]
    else:
        comparisons_to_do = list(combinations(ref_pairs, 2))
    results = []
    for (ref_id, ref_blocks), (other_id, other_blocks) in comparisons_to_do:
        ref_dimensions, ref_is_ref, ref_orientation = picinfo[ref_id]
        other_dimensions, other_is_ref, other_orientation = picinfo[other_id]
        if ref_is_ref and other_is_ref:
            continue
        if ref_dimensions != other_dimensions:
            if match_rotated:
                rotated_ref_dimensions = (ref_dimensions[1], ref_dimensions[0])
                if rotated_ref_dimensions != other_dimensions:
                    continue
            else:
                continue

        if match_rotated:
            # Every orientation of ref against the stored (unrotated) pixels of other.
            candidates = [(ref_blocks[i], other_blocks[0]) for i in range(8)]
        else:
            # Without rotation matching, only the blocks for each picture's own orientation are
            # computed, and they're stored at index orientation - 1. Compare those, upright.
            candidates = [
                (
                    pick_blocks(ref_blocks, ref_orientation),
                    pick_blocks(other_blocks, other_orientation),
                )
            ]

        for first, second in candidates:
            try:
                diff = avgdiff(first, second, limit, MIN_ITERATIONS)
                percentage = 100 - diff
            except (DifferentBlockCountError, NoBlocksError):
                percentage = 0
            if percentage >= threshold:
                results.append((ref_id, other_id, percentage))
                break

    cache.close()
    return results


def getmatches(
    pictures,
    cache_path,
    threshold,
    match_scaled=False,
    match_rotated=False,
    j=job.nulljob,
    workers=None,
    fast_decode=True,
):
    orientations = {}

    def get_orientation_index(p):
        # Only needed when a cache entry has blocks for all 8 orientations (see pick_blocks). We
        # don't know that here, so we use what's cheap: the orientation found while analyzing, or
        # None, in which case async_compare falls back on the only computed orientation.
        orientation = getattr(p, "_cached_orientation", None)
        if orientation is None:
            return None
        return max(orientation - 1, 0)

    def get_picinfo(p):
        if p.cache_id not in orientations:
            orientations[p.cache_id] = None if match_rotated else get_orientation_index(p)
        orientation_index = orientations[p.cache_id]
        if match_scaled:
            return ((None, None), p.is_ref, orientation_index)
        else:
            return (p.dimensions, p.is_ref, orientation_index)

    def collect_results(collect_all=False):
        # collect results and wait until the queue is small enough to accomodate a new results.
        nonlocal async_results, matches, comparison_count, comparisons_to_do
        limit = 0 if collect_all else RESULTS_QUEUE_LIMIT
        while len(async_results) > limit:
            ready, working = extract(lambda r: r.ready(), async_results)
            for result in ready:
                matches += result.get()
                async_results.remove(result)
                comparison_count += 1
        # About the NOQA below: I think there's a bug in pyflakes. To investigate...
        progress_msg = tr("Performed %d/%d chunk matches") % (
            comparison_count,
            len(comparisons_to_do),
        )  # NOQA
        j.set_progress(comparison_count, progress_msg)

    j = j.start_subjob([3, 7])
    pictures = prepare_pictures(
        pictures, cache_path, not match_scaled, match_rotated, j=j, workers=workers, fast_decode=fast_decode
    )
    j = j.start_subjob([9, 1], tr("Preparing for matching"))
    cache = get_cache(cache_path)
    id2picture = {}
    for picture in pictures:
        try:
            picture.cache_id = cache.get_id(picture.unicode_path)
            id2picture[picture.cache_id] = picture
        except ValueError:
            pass
    cache.close()
    pictures = [p for p in pictures if hasattr(p, "cache_id")]
    pool = multiprocessing.Pool()
    async_results = []
    matches = []
    chunks = get_chunks(pictures)
    # We add a None element at the end of the chunk list because each chunk has to be compared
    # with itself. Thus, each chunk will show up as a ref_chunk having other_chunk set to None once.
    comparisons_to_do = list(combinations(chunks + [None], 2))
    comparison_count = 0
    j.start_job(len(comparisons_to_do))
    try:
        for ref_chunk, other_chunk in comparisons_to_do:
            picinfo = {p.cache_id: get_picinfo(p) for p in ref_chunk}
            ref_ids = [p.cache_id for p in ref_chunk]
            if other_chunk is not None:
                other_ids = [p.cache_id for p in other_chunk]
                picinfo.update({p.cache_id: get_picinfo(p) for p in other_chunk})
            else:
                other_ids = None
            args = (ref_ids, other_ids, cache_path, threshold, picinfo, match_rotated)
            async_results.append(pool.apply_async(async_compare, args))
            collect_results()
        collect_results(collect_all=True)
    except MemoryError:
        # Rare, but possible, even in 64bit situations (ref #264). What do we do now? We free us
        # some wiggle room, log about the incident, and stop matching right here. We then process
        # the matches we have. The rest of the process doesn't allocate much and we should be
        # alright.
        del (
            comparisons_to_do,
            chunks,
            pictures,
        )  # some wiggle room for the next statements
        logging.warning("Ran out of memory when scanning! We had %d matches.", len(matches))
        del matches[-len(matches) // 3 :]  # some wiggle room to ensure we don't run out of memory again.
    pool.close()
    result = []
    myiter = j.iter_with_progress(
        iterconsume(matches, reverse=False),
        tr("Verified %d/%d matches"),
        every=10,
        count=len(matches),
    )
    for ref_id, other_id, percentage in myiter:
        ref = id2picture[ref_id]
        other = id2picture[other_id]
        if percentage == 100 and ref.digest != other.digest:
            percentage = 99
        if percentage >= threshold:
            ref.dimensions  # pre-read dimensions for display in results
            other.dimensions
            result.append(get_match(ref, other, percentage))
    pool.join()
    return result


multiprocessing.freeze_support()
