import os
import sys

if __package__ in (None, ''):  # python /path/to/ty_lsp instead of python -m ty_lsp
    package = os.path.dirname(os.path.realpath(__file__))
    if sys.path and os.path.realpath(sys.path[0]) == package:
        sys.path.pop(0)
    sys.path.insert(0, os.path.dirname(package))

from ty_lsp.server import main

sys.exit(main())
