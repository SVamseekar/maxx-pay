"""The WebAuthn library, loaded when a passkey is first used. With what it brings it takes several
megabytes, and a Durable Object has 128 MB for everything."""


def __getattr__(name: str):
    if name.startswith("__"):  # asked by the import system, not by Maxx
        raise AttributeError(name)
    import webauthn
    from webauthn.helpers import exceptions, structs

    for place in (webauthn, webauthn.helpers, exceptions, structs):
        if hasattr(place, name):
            return getattr(place, name)
    raise AttributeError(name)
