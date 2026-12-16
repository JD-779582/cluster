import os
import unittest

os.environ.setdefault("LICENSE_HASH_KEY", "unit-test-license-hash-key-at-least-thirty-two")

from card_codes import decrypt, encrypt


class CardCodeEncryptionTests(unittest.TestCase):
    def test_encrypted_card_codes_round_trip_without_plaintext_storage(self):
        card_code = "CRE30AB-12CD-34EF-56GH"

        encrypted = encrypt(card_code)

        self.assertNotEqual(encrypted, card_code)
        self.assertNotIn(card_code, encrypted)
        self.assertEqual(decrypt(encrypted), card_code)

    def test_old_or_invalid_ciphertext_has_no_recoverable_code(self):
        self.assertIsNone(decrypt(None))
        self.assertIsNone(decrypt("invalid ciphertext"))


if __name__ == "__main__":
    unittest.main()
