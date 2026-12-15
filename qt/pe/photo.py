# Copyright 2016 Hardcoded Software (http://www.hardcoded.net)
#
# This software is licensed under the "GPLv3" License as described in the "LICENSE" file,
# which should be included with this package. The terms are also available at
# http://www.gnu.org/licenses/gpl-3.0.html

import logging

from PyQt5.QtGui import QImage, QImageReader, QTransform

from core.pe.photo import Photo as PhotoBase
from core.pe import fastblocks

from qt.pe.block import getblocks


class File(PhotoBase):
    # RAW and PSD files are read with core.pe.fastblocks (embedded preview, Pillow)
    HANDLED_EXTS = PhotoBase.HANDLED_EXTS | fastblocks.extra_handled_exts()

    def _is_extra_format(self):
        return fastblocks.get_ext(str(self.path)) in fastblocks.extra_handled_exts()

    def get_orientation(self):
        if self._is_extra_format() and not hasattr(self, "_cached_orientation"):
            try:
                orientation, _ = fastblocks.read_header(str(self.path))
                self._cached_orientation = orientation
            except Exception:
                self._cached_orientation = 0
        return super().get_orientation()

    def _plat_get_dimensions(self):
        if self._is_extra_format():
            try:
                _, dimensions = fastblocks.read_header(str(self.path))
                return tuple(dimensions)
            except Exception:
                logging.warning("Could not read image '%s'", str(self.path))
                return (0, 0)
        try:
            ir = QImageReader(str(self.path))
            size = ir.size()
            if size.isValid():
                return (size.width(), size.height())
            else:
                return (0, 0)
        except OSError:
            logging.warning("Could not read image '%s'", str(self.path))
            return (0, 0)

    def _plat_get_blocks(self, block_count_per_side, orientation):
        if self._is_extra_format():
            image, _, _ = fastblocks.open_picture(str(self.path), draft=False)
            return fastblocks.blocks_from_image(image, block_count_per_side, orientation)
        image = QImage(str(self.path))
        image = image.convertToFormat(QImage.Format_RGB888)
        if not isinstance(orientation, int):
            logging.warning(
                "Orientation for file '%s' was a %s '%s', not an int.",
                str(self.path),
                type(orientation),
                orientation,
            )
            try:
                orientation = int(orientation)
            except Exception as e:
                logging.exception(
                    "Skipping transformation because could not convert %s to int. %s",
                    type(orientation),
                    e,
                )
                return getblocks(image, block_count_per_side)
        # MYSTERY TO SOLVE: For reasons I cannot explain, orientations 5 and 7 don't work for
        # duplicate scanning. The transforms seems to work fine (if I try to save the image after
        # the transform, we see that the image has been correctly flipped and rotated), but the
        # analysis part yields wrong blocks. I spent enought time with this feature, so I'll leave
        # like that for now. (by the way, orientations 5 and 7 work fine under Cocoa)
        if 2 <= orientation <= 8:
            t = QTransform()
            if orientation == 2:
                t.scale(-1, 1)
            elif orientation == 3:
                t.rotate(180)
            elif orientation == 4:
                t.scale(1, -1)
            elif orientation == 5:
                t.scale(-1, 1)
                t.rotate(90)
            elif orientation == 6:
                t.rotate(90)
            elif orientation == 7:
                t.scale(-1, 1)
                t.rotate(270)
            elif orientation == 8:
                t.rotate(270)
            image = image.transformed(t)
        return getblocks(image, block_count_per_side)
