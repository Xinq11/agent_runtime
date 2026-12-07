"""Verify default `PgOssStore` and `LocalFileStore` satisfy the reusable storage contracts."""

from __future__ import annotations

import tempfile
from typing import Protocol, runtime_checkable
import unittest

from agent_runtime.infra.files import LocalFileStore
from agent_runtime.testing import (
    ObjectStoreContractTestMixin,
    StorageContractTestMixin,
    assert_protocol_signatures,
)
from tests._pg_harness import reset_test_db


@runtime_checkable
class _SampleProto(Protocol):
    def read(self, key: str, opt: int = 1) -> bytes: ...


class TestSignatureValidator(unittest.TestCase):
    def test_rejects_extra_required_param_and_incompatible_passing_kind(self):
        class ExtraRequired:
            def read(self, key: str, required_extra: str, opt: int = 1) -> bytes:
                return b""

        class KwOnlyKey:
            def read(self, *, key: str, opt: int = 1) -> bytes:
                return b""

        class MissingDefault:
            def read(self, key: str, opt: int) -> bytes:
                return b""

        class ValidImpl:
            def read(self, key: str, opt: int = 1, extra_opt: bool = False) -> bytes:
                return b""

        with self.assertRaisesRegex(AssertionError, "unexpected required parameter 'required_extra'"):
            assert_protocol_signatures(ExtraRequired(), _SampleProto)
        with self.assertRaisesRegex(AssertionError, "cannot be passed positionally"):
            assert_protocol_signatures(KwOnlyKey(), _SampleProto)
        with self.assertRaisesRegex(AssertionError, "must be optional"):
            assert_protocol_signatures(MissingDefault(), _SampleProto)
        assert_protocol_signatures(ValidImpl(), _SampleProto)


class TestLocalFileStoreContract(ObjectStoreContractTestMixin, unittest.TestCase):
    def make_object_store(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        return LocalFileStore(tmp.name)


class TestPgOssStoreContract(StorageContractTestMixin, unittest.TestCase):
    def make_store(self):
        return reset_test_db()


if __name__ == "__main__":
    unittest.main()
