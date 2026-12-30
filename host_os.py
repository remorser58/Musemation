"""What macOS, Linux and Windows do differently, behind one set of names.

The rest of the program says what it needs: a folder only its owner can open, a lock one process
holds, a file reached without following links, a helper that ends with everything it started.
host_posix.py and host_windows.py each say how their system does that, under the same names, so no
other file asks which system it runs on to keep state safe. A test compares the two lists.

These three files are the same in Duetomation, Musemation, Keyrimation, Birdomation and Picklimation.
Change them together.
"""
import os

if os.name == "nt":
    from host_windows import *  # noqa: F401,F403
else:
    from host_posix import *  # noqa: F401,F403
