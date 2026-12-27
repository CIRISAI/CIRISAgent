"""One list of certificate issuers for every connection that CIRIS opens on Android.

Python finds no list of its own there. Chaquopy brings one with the build tool and puts it under every default context,
the ones of aiohttp and urllib among them; httpx asks certifi. certifi's can be renewed without a new build tool, so all
of them take that one.
"""

import ssl

import certifi


def use_certifis() -> str:
    """Every default context of this process trusts certifi's issuers from now on. Returns what the log says about it.

    To be called before anything makes a context: aiohttp makes its own once, when it is imported.
    """

    def set_default_verify_paths(self: ssl.SSLContext) -> None:
        self.load_verify_locations(certifi.where())

    ssl.SSLContext.set_default_verify_paths = set_default_verify_paths  # type: ignore[method-assign]
    issuers = ssl.create_default_context().get_ca_certs()
    return f"{len(issuers)} certificate issuers from certifi {certifi.__version__}"
