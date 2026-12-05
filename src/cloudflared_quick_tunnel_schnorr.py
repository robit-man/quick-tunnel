"""BIP-340 signatures using the platform's libsecp256k1."""

from ctypes import CDLL, c_char_p, c_int, c_size_t, c_uint, c_void_p, create_string_buffer
from ctypes.util import find_library
from secrets import token_bytes
from weakref import finalize


class SystemSchnorr:
    def __init__(self):
        path = find_library("secp256k1")
        if not path:
            raise OSError("libsecp256k1 is unavailable")
        lib = CDLL(path)

        def bind(name, result, *args):
            function = getattr(lib, "secp256k1_" + name)
            function.restype = result
            function.argtypes = args
            return function

        create = bind("context_create", c_void_p, c_uint)
        destroy = bind("context_destroy", None, c_void_p)
        randomize = bind("context_randomize", c_int, c_void_p, c_char_p)
        make_keypair = bind("keypair_create", c_int, c_void_p, c_void_p, c_char_p)
        get_public = bind("keypair_xonly_pub", c_int, c_void_p, c_void_p, c_void_p, c_void_p)
        serialize = bind("xonly_pubkey_serialize", c_int, c_void_p, c_void_p, c_void_p)
        self._parse = bind("xonly_pubkey_parse", c_int, c_void_p, c_void_p, c_char_p)
        self._sign = bind("schnorrsig_sign32", c_int, c_void_p, c_void_p, c_char_p, c_void_p, c_char_p)
        self._verify = bind("schnorrsig_verify", c_int, c_void_p, c_char_p, c_char_p, c_size_t, c_void_p)

        self._context = create(1)  # SECP256K1_CONTEXT_NONE
        if not self._context:
            raise OSError("Could not create a libsecp256k1 context")
        finalize(self, destroy, self._context)
        if not randomize(self._context, token_bytes(32)):
            raise OSError("Could not randomize the libsecp256k1 context")

        # The extrakeys header defines the opaque keypair and x-only public key sizes.
        self._pair = create_string_buffer(96)
        while not make_keypair(self._context, self._pair, token_bytes(32)):
            pass
        public = create_string_buffer(64)
        encoded = create_string_buffer(32)
        if not (get_public(self._context, public, None, self._pair) and serialize(self._context, encoded, public)):
            raise OSError("Could not serialize the Nostr public key")
        self.public_key = encoded.raw

    def sign(self, digest):
        signature = create_string_buffer(64)
        if len(digest) != 32 or not self._sign(self._context, signature, digest, self._pair, token_bytes(32)):
            raise ValueError("Could not sign the Nostr event")
        return signature.raw

    def verify(self, public_key, signature, digest):
        if len(public_key) != 32 or len(signature) != 64 or len(digest) != 32:
            return False
        public = create_string_buffer(64)
        return bool(self._parse(self._context, public, public_key) and
                    self._verify(self._context, signature, digest, len(digest), public))


if __name__ == "__main__":
    SystemSchnorr()
