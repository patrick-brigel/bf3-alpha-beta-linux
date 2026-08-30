"""A native Blaze backend for the Battlefield 3 alpha and beta builds.

The 2020 repack shipped this service as Python 2.7 bytecode plus a Windows
redirector binary, which meant the whole backend had to run under Wine.  This
package is a clean-room rewrite of that protocol layer for Python 3: pure
standard library, one asyncio process, no Wine and no OpenSSL dependency.
"""

__version__ = "1.0.0"
