"""The towns CIRIS knows without asking anybody: ``cities.dat`` (see README.md here, and ``logic/utils/places.py``).

This file makes the folder a package, which is what gets it unpacked on Android: Chaquopy takes only folders with an
``__init__.py`` out of the app, and SQLite needs the list as a real file.
"""
