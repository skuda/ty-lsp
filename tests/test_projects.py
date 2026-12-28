from support import TY_TABLE, Tree, write
from ty_lsp.projects import has_ty_config, nested_projects, project_folders, project_for_file

NO_TY = '[project]\nname = "x"\n\n[tool.ruff]\nline-length = 100\n'


class TestConfigDetection(Tree):
    def test_ty_toml_counts(self) -> None:
        write(self.p('ty.toml'))
        self.assertTrue(has_ty_config(self.root))

    def test_pyproject_with_tool_ty_counts(self) -> None:
        write(self.p('pyproject.toml'), TY_TABLE)
        self.assertTrue(has_ty_config(self.root))

    def test_pyproject_without_tool_ty_does_not_count(self) -> None:
        write(self.p('pyproject.toml'), NO_TY)
        self.assertFalse(has_ty_config(self.root))

    def test_broken_pyproject_does_not_count(self) -> None:
        write(self.p('pyproject.toml'), '[tool.ty\n')
        self.assertFalse(has_ty_config(self.root))

    def test_pyproject_whose_tool_is_not_a_table_does_not_count(self) -> None:
        write(self.p('pyproject.toml'), 'tool = 1\n')
        self.assertFalse(has_ty_config(self.root))


class TestProjectSearch(Tree):
    def test_nested_project_is_found_and_skipped_dirs_are_not(self) -> None:
        write(self.p('backend', 'api', 'pyproject.toml'), TY_TABLE)
        write(self.p('node_modules', 'pkg', 'pyproject.toml'), TY_TABLE)
        write(self.p('.claude', 'worktrees', 'pyproject.toml'), TY_TABLE)
        write(self.p('a', 'b', 'c', 'd', 'pyproject.toml'), TY_TABLE)  # depth 4: beyond MAX_DEPTH
        self.assertEqual(nested_projects(self.root), [self.p('backend', 'api')])

    def test_root_project_wins_over_nested_ones(self) -> None:
        write(self.p('ty.toml'))
        write(self.p('backend', 'api', 'pyproject.toml'), TY_TABLE)
        self.assertEqual(project_folders(self.root), [self.root])

    def test_root_without_projects_stays(self) -> None:
        write(self.p('src', 'x.py'))
        self.assertEqual(project_folders(self.root), [self.root])

    def test_project_for_file_walks_up(self) -> None:
        write(self.p('backend', 'api', 'pyproject.toml'), TY_TABLE)
        write(self.p('backend', 'api', 'core', 'x.py'))
        self.assertEqual(project_for_file(self.p('backend', 'api', 'core', 'x.py')), self.p('backend', 'api'))
        self.assertIsNone(project_for_file(self.p('scripts', 'y.py')))
