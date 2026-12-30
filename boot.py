"""
Runs once when the board powers up, before code.py. Its only job is updates.

code.py normally can't write to the CIRCUITPY drive, and only boot.py can change
that while a computer may be plugged in. So an update takes two restarts:

1. "Install" on the dashboard sets a flag and restarts. This file then opens the
   drive for code.py, which downloads the new files next to the old ones (as
   *.new), checks them, and lists them in update_files.txt.
2. After the next restart this file puts the new files in place. If the power
   goes while it does, it simply carries on at the next start.
"""
import os
import storage
import microcontroller

UPDATE_LIST = "update_files.txt"
FLAG = len(microcontroller.nvm) - 1  # last byte of the board's memory: 1 = update asked for, 2 = drive is open, 255 = neither


def put_in_place():
    with open(UPDATE_LIST, "r") as f:
        paths = [line.strip() for line in f.read().split("\n") if line.strip()]
    for path in paths:
        try:
            os.stat(path + ".new")
        except OSError:
            continue  # done before the power went
        try:
            os.remove(path)
        except OSError:
            pass  # a file the old version didn't have
        os.rename(path + ".new", path)
        print("Updated", path)
    os.remove(UPDATE_LIST)


try:
    # Memory that was never used can hold anything, so look for code.py's mark first
    flag = microcontroller.nvm[FLAG] if bytes(microcontroller.nvm[0:4]) == b"CTv1" else 0
    if UPDATE_LIST in os.listdir("/"):
        storage.remount("/", readonly=False)
        put_in_place()
        storage.remount("/", readonly=True)
    if flag == 1:
        storage.remount("/", readonly=False)
        microcontroller.nvm[FLAG] = 2
    elif flag == 2:
        microcontroller.nvm[FLAG] = 255
except Exception as e:  # never keep the ticker from starting
    print("Update step failed:", e)
