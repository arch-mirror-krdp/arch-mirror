"""Test helper: carries finished chunks from the downloader's write dir to the receiver's read dir.

Like a network share or a transfer tool, the copy shows up at the destination while it is still
being written; the receiver has to cope (it waits until a file has settled). An optional 4th
argument N drops the Nth chunk instead, like a lossy link.
"""

import os
import shutil
import sys
import time

src, dst, suffix = sys.argv[1:4]
drop = int(sys.argv[4]) if len(sys.argv) > 4 else 0
seen = 0
while True:
    for name in sorted(os.listdir(src)):
        if name.endswith(suffix):
            seen += 1
            if seen != drop:
                shutil.copyfile(os.path.join(src, name), os.path.join(dst, name))
            os.unlink(os.path.join(src, name))
            print(f"{'dropped' if seen == drop else 'moved'} {name}", flush=True)
    time.sleep(1)
