"""Quota accounting includes extraction bytes and uses the post-pruning state."""
import os
import unittest
from unittest.mock import patch
from agent_runtime import AuthScope
from agent_runtime.framework.core.contracts.artifacts import StorageQuotaExceeded
from tests._pg_harness import reset_test_db


class WorkspaceQuotaTests(unittest.TestCase):
    def setUp(self):
        self.store = reset_test_db()
        self.before_bytes = sum(p.stat().st_size for p in self.store.oss.root.rglob('*') if p.is_file())
        self.scope = AuthScope('quota-owner')
        self.store.create_thread(self.scope, 'quota', 'quota')

    def write(self, raw, text, path='uploads/doc.bin'):
        return self.store.write_workspace_binary('quota', path, raw, extracted_text=text,
                    is_binary=True, actor_id=self.scope.user_id)

    def test_extraction_utf8_bytes_enforced_by_user_and_global_quotas(self):
        for user, total in (('100', '0'), ('0', '100')):
            with self.subTest(user=user, total=total), patch.dict(os.environ,
                    AGENT_MAX_USER_STORAGE_BYTES=user, AGENT_MAX_TOTAL_STORAGE_BYTES=total):
                with self.assertRaises(StorageQuotaExceeded):
                    self.write(b'x'*10, '中'*40)  # 10 + 120 bytes, not 10 + 40 chars.
                self.assertEqual(self.store.list_workspace_files('quota'), [])
        rec = self.write(b'x'*10, '中'*20)
        self.assertEqual(rec.size_bytes, 10)
        with patch.dict(os.environ, AGENT_MAX_USER_STORAGE_BYTES='100', AGENT_MAX_TOTAL_STORAGE_BYTES='0'):
            with self.assertRaises(StorageQuotaExceeded):
                self.write(b'y'*10, '中'*10, path='uploads/other.bin')  # 70 + 40 > 100.
        self.assertEqual(self.store.read_workspace_bytes('quota', 'uploads/doc.bin')[0], b'x'*10)

    def test_draft_pruning_and_archived_extraction_share_one_accounting_rule(self):
        # Each version is 1 original byte + 3 extracted UTF-8 bytes.
        with patch.dict(os.environ, AGENT_MAX_USER_STORAGE_BYTES='8', AGENT_MAX_TOTAL_STORAGE_BYTES='8'):
            for raw in (b'A', b'B', b'C'):
                self.write(raw, '中')
            self.assertEqual(self.store.read_workspace_bytes('quota', 'uploads/doc.bin')[0], b'C')
            rows = self.store.rows('SELECT size_bytes, extracted_size_bytes FROM workspace_upload_versions')
            self.assertEqual(rows, [{'size_bytes': 1, 'extracted_size_bytes': 3}])
            with self.assertRaises(StorageQuotaExceeded):
                self.write(b'DD', '中')
            self.assertEqual(self.store.read_workspace_bytes('quota', 'uploads/doc.bin')[0], b'C')
            self.assertEqual(sum(p.stat().st_size for p in self.store.oss.root.rglob('*') if p.is_file()) - self.before_bytes, 8)

    def test_plain_text_does_not_count_same_blob_twice(self):
        with patch.dict(os.environ, AGENT_MAX_USER_STORAGE_BYTES='3', AGENT_MAX_TOTAL_STORAGE_BYTES='3'):
            rec = self.store.write_workspace_file('quota', 'text.txt', '中', actor_id=self.scope.user_id)
            self.assertEqual(rec.size_bytes, 3)
            self.assertEqual(self.store.rows('SELECT extracted_size_bytes FROM workspace_files')[0]['extracted_size_bytes'], 0)

    def test_obviously_oversized_write_rejected_before_blob_io(self):
        with patch.dict(os.environ, AGENT_MAX_USER_STORAGE_BYTES='100', AGENT_MAX_TOTAL_STORAGE_BYTES='0'):
            with patch.object(self.store.oss, 'put_bytes') as put_bytes, patch.object(self.store.oss, 'put_text') as put_text:
                with self.assertRaises(StorageQuotaExceeded):
                    self.write(b'x' * 10, '中' * 40)
                put_bytes.assert_not_called()
                put_text.assert_not_called()

    def test_file_count_limit_rejects_new_path_cleans_blobs_and_allows_overwrite(self):
        self.store.write_workspace_binary(
            'quota', 'uploads/doc.bin', b'A', extracted_text='中',
            is_binary=True, actor_id=self.scope.user_id, max_files_per_thread=1,
        )
        after_first = sum(p.stat().st_size for p in self.store.oss.root.rglob('*') if p.is_file())
        with self.assertRaises(ValueError):
            self.store.write_workspace_binary(
                'quota', 'uploads/second.bin', b'B', extracted_text='文',
                is_binary=True, actor_id=self.scope.user_id, max_files_per_thread=1,
            )
        self.assertEqual(
            sum(p.stat().st_size for p in self.store.oss.root.rglob('*') if p.is_file()),
            after_first,
        )
        rec = self.store.write_workspace_binary(
            'quota', 'uploads/doc.bin', b'C', extracted_text='新',
            is_binary=True, actor_id=self.scope.user_id, max_files_per_thread=1,
        )
        self.assertEqual(rec.version, 2)
        self.assertEqual(self.store.read_workspace_bytes('quota', 'uploads/doc.bin')[0], b'C')
