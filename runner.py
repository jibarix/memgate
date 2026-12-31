"""How memgate's commands start Python on this system. The hooks and the permission rules match this
exact text, so every command memgate prints or allows uses it."""
import os

CODE_VERSION = "1.16.0"  # equal to version.py, mem.py and hook.py: the hook checks they match

RUN = "py -3.13 -I" if os.name == "nt" else "python3 -I"


def command(script) -> str:
    """RUN and a script's path as one command: forward slashes, in quotes if the path has a space."""
    path = str(script).replace("\\", "/")
    return f'{RUN} "{path}"' if " " in path else f"{RUN} {path}"
