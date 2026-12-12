"""Obviously-invalid placeholder values used ONLY to test that the redactor recognises
these *formats*. They are all zeros / repeated characters and do not belong to anyone.
No realistic card, government-ID or passport numbers are used anywhere in this repo."""

CARD_PLACEHOLDER = "0000 0000 0000 0000"        # all zeros (passes Luhn, not a real card)
CARD_BAD_CHECKSUM = "0000 0000 0000 0001"       # fails Luhn -> must NOT be redacted
SSN_FORMAT_PLACEHOLDER = "000-00-0000"          # never issued
AADHAAR_FORMAT_PLACEHOLDER = "2222 2222 2222"   # repeated digits
PAN_FORMAT_PLACEHOLDER = "AAAAA0000A"
PASSPORT_FORMAT_PLACEHOLDER = "A0000000"
IBAN_FORMAT_PLACEHOLDER = "XX00 AAAA BBBB CCCC"
EMAIL = "asha.demo@example.test"                # synthetic, reserved .test domain
PHONE = "+1 555 010 0000"                       # 555-01xx fictional range
FAKE_API_KEY = "sk-" + "x" * 24
