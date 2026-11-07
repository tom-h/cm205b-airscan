---
status: accepted
---

# Implement the first service core in Python 3

The first CM205b AirScan service will be implemented in Python 3 with typed,
testable boundaries around USB acquisition, geometry, image processing, eSCL,
and host integration. Python was selected over Rust because bounded full-page
600-dpi acquisition and encoding had been demonstrated using Python and Pillow,
and Python offers the shortest path to readable
test-driven development; C was rejected because this release is not a SANE
backend. Performance-sensitive components may be replaced behind those
boundaries if measured limits require it.
