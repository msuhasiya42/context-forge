"""Authenticated encryption for OAuth tokens stored on integration connections."""

import base64
import binascii
import json
import secrets

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from pydantic import ValidationError

from contextforge.core.entities.integration import IntegrationTokens
from contextforge.core.integration_ports import IntegrationProviderError

_NONCE_BYTES = 12


class TokenCipherError(IntegrationProviderError):
    """The configured key or encrypted token record could not be used."""


class TokenCipher:
    def __init__(self, key: str) -> None:
        try:
            raw_key = base64.b64decode(key, validate=True)
        except (ValueError, binascii.Error):
            raise TokenCipherError("CONTEXTFORGE_TOKEN_KEY must be 32 bytes in base64.") from None
        if len(raw_key) != 32:
            raise TokenCipherError("CONTEXTFORGE_TOKEN_KEY must be 32 bytes in base64.")
        self._cipher = AESGCM(raw_key)

    def encrypt(self, tokens: IntegrationTokens, *, user_id: str, integration_id: str) -> str:
        nonce = secrets.token_bytes(_NONCE_BYTES)
        ciphertext = self._cipher.encrypt(
            nonce, tokens.model_dump_json().encode(), _binding(user_id, integration_id)
        )
        return base64.b64encode(nonce + ciphertext).decode("ascii")

    def decrypt(self, encrypted: str, *, user_id: str, integration_id: str) -> IntegrationTokens:
        try:
            payload = base64.b64decode(encrypted, validate=True)
            plaintext = self._cipher.decrypt(
                payload[:_NONCE_BYTES],
                payload[_NONCE_BYTES:],
                _binding(user_id, integration_id),
            )
            return IntegrationTokens.model_validate_json(plaintext)
        except (ValueError, InvalidTag, ValidationError):
            raise TokenCipherError("Integration credentials could not be decrypted.") from None


def _binding(user_id: str, integration_id: str) -> bytes:
    return json.dumps([user_id, integration_id]).encode()
