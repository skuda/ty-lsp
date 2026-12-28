import os
import shutil
import unittest.mock

from support import Tree, write
from ty_lsp.executable import find_ty, sha256_of


class TestBinary(Tree):
    def venv_ty(self, body: str = '#!/bin/sh\nexit 0\n') -> str:
        ty = self.p('backend', 'api', '.venv', 'bin', 'ty')
        write(ty, body)
        os.chmod(ty, 0o755)
        return ty

    def find(self) -> str:
        found = find_ty([self.p('backend', 'api')], self.root, {'PATH': '', 'XDG_CACHE_HOME': self.p('cache')})
        assert found is not None
        return found

    def cache_entry(self, ty: str) -> str:
        return self.p('cache', 'ty-lsp', sha256_of(ty)[:16], 'ty')

    def test_explicit_binary_wins(self) -> None:
        self.assertEqual(find_ty([self.root], self.root, {'TY_LSP_BIN': '/x/ty', 'PATH': ''}), '/x/ty')

    def test_project_venv_binary_runs_as_a_copy_per_content(self) -> None:
        ty = self.venv_ty('#!/bin/sh\necho a\n')
        first = self.find()
        self.assertEqual(first, self.cache_entry(ty))
        self.assertTrue(os.access(first, os.X_OK))
        self.assertEqual(self.find(), first)
        self.venv_ty('#!/bin/sh\necho b\n')  # another build, whatever version it reports
        second = self.find()
        self.assertNotEqual(second, first)
        self.assertEqual(second, self.cache_entry(ty))
        with open(second) as f:
            self.assertEqual(f.read(), '#!/bin/sh\necho b\n')
        with open(first) as f:
            self.assertEqual(f.read(), '#!/bin/sh\necho a\n')

    def test_unreadable_binary_is_run_itself(self) -> None:
        ty = self.venv_ty()
        os.chmod(ty, 0o111)
        self.assertEqual(self.find(), ty)

    def test_copy_that_is_not_executable_keeps_the_venv_binary(self) -> None:
        ty = self.venv_ty()
        with open(ty) as f:
            write(self.cache_entry(ty), f.read())  # the right bytes, mode 0644
        self.assertEqual(self.find(), ty)

    def test_cached_copy_with_other_bytes_is_copied_again(self) -> None:
        ty = self.venv_ty('#!/bin/sh\necho a\n')
        entry = self.cache_entry(ty)
        write(entry, '#!/bin/sh\n')  # e.g. cut short by a crash
        os.chmod(entry, 0o755)
        self.assertEqual(self.find(), entry)
        with open(entry) as f:
            self.assertEqual(f.read(), '#!/bin/sh\necho a\n')

    def test_copy_that_does_not_match_the_hashed_binary_keeps_the_venv_binary(self) -> None:
        ty = self.venv_ty()
        expected = self.cache_entry(ty)
        real_copy = shutil.copy2

        def copy_other_bytes(src: str, dst: str) -> None:
            real_copy(src, dst)
            with open(dst, 'a') as f:
                f.write('# other build\n')

        with unittest.mock.patch.object(shutil, 'copy2', copy_other_bytes):
            self.assertEqual(self.find(), ty)
        self.assertEqual(os.listdir(os.path.dirname(expected)), [])

    def test_no_binary_gives_none(self) -> None:
        self.assertIsNone(find_ty([self.root], self.root, {'PATH': ''}))
