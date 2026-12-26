"""A Ren'Py editor (``RENPY_EDIT_PY``) that opens nothing.

When a game launched for an agent crashes, Ren'Py opens ``traceback.txt`` in
the system editor, which puts a window on the user's desktop. Launched games
get this editor instead; the report stays in ``traceback.txt`` / ``errors.txt``
in the project folder. It silences every editor entry point (the error
screen's Open, Shift+E, the developer file list, ``EditFile``).
"""


class Editor(object):
    """The ``renpy.editor.Editor`` interface, with every call a no-op."""

    def begin(self, new_window=False, **kwargs):
        """Start an editing transaction: nothing to do."""

    def open(self, filename, line=None, **kwargs):
        """Open ``filename`` at ``line``: deliberately does nothing."""

    def end(self, **kwargs):
        """End the transaction: nothing to do."""
