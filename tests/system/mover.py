"""Test helper: carries finished chunks from the downloader's write dir to the receiver's read dir.

Like a network share or a transfer tool, the copy shows up at the destination while it is still
being written; the receiver has to cope (it waits until a file has settled).
"""

import os
import shutil
import sys
import time

src, dst, suffix = sys.argv[1:4]
while True:
    for name in sorted(os.listdir(src)):
        if name.endswith(suffix):
            shutil.copyfile(os.path.join(src, name), os.path.join(dst, name))
            os.unlink(os.path.join(src, name))
            print(f"moved {name}", flush=True)
    time.sleep(1)
