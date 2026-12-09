# coding: utf-8

import os

from unittest import mock
from unittest.mock import MagicMock

import pytest
from pyrpkg import rpkgError
from munch import Munch

from base import Base

from copr_dist_git.package_import import (
    _check_import_workdir,
    import_package,
    my_upload_fabric,
    refresh_cgit_listing,
    setup_git_repo,
)

from copr_dist_git.exceptions import PackageImportException
from copr_dist_git.helpers import distgit_cmd_path

MODULE_REF = 'copr_dist_git.package_import'


@pytest.fixture
def mc_os_setgid():
    with mock.patch("{}.os.setgid".format(MODULE_REF)) as handle:
        yield handle


@pytest.fixture
def mc_subprocess_check_output():
    with mock.patch("{}.subprocess.check_output".format(MODULE_REF)) as handle:
        yield handle


@pytest.fixture
def mc_helpers():
    with mock.patch("{}.helpers".format(MODULE_REF)) as handle:
        yield handle


@pytest.fixture
def mc_shutil():
    with mock.patch("{}.shutil".format(MODULE_REF)) as handle:
        yield handle


@pytest.fixture
def mc_sync_branch():
    with mock.patch("{}.sync_branch".format(MODULE_REF)) as handle:
        yield handle


@pytest.fixture
def mc_refresh_cgit_listing():
    with mock.patch("{}.refresh_cgit_listing".format(MODULE_REF)) as handle:
        yield handle


@pytest.fixture
def mc_setup_git_repo():
    with mock.patch("{}.setup_git_repo".format(MODULE_REF)) as handle:
        yield handle


@pytest.fixture
def mc_pyrpkg_commands():
    with mock.patch("{}.Commands".format(MODULE_REF)) as handle:
        yield handle


class TestPackageImport(Base):

    def test_my_upload(self, mc_os_setgid):
         filename = "source"
         source_path = os.path.join(self.tmp_dir_name, filename)
         with open(source_path, "w") as handle:
             handle.write("1")

         reponame = self.PROJECT_NAME
         target = "/".join([
             self.lookaside_location, reponame, filename, self.FILE_HASH, filename
         ])
         assert not os.path.exists(target)
         my_upload = my_upload_fabric(self.opts)
         my_upload("", reponame, source_path, self.FILE_HASH)
         assert os.path.isfile(target)

    def test_import_workdir_on_lookaside_fs(self):
        # the usual case — the workdir is on the same filesystem as the
        # lookaside cache, the check passes
        os.makedirs(self.opts.import_workdir)
        os.makedirs(self.lookaside_location)
        _check_import_workdir(self.opts)

    def test_import_workdir_elsewhere(self):
        # a readable error upfront, instead of a cryptic cross-device
        # link failure in the middle of an import
        os.makedirs(self.opts.import_workdir)
        os.makedirs(self.lookaside_location)
        foreign_dev = os.stat(self.lookaside_location).st_dev + 1
        real_stat = os.stat

        def fake_stat(path, *args, **kwargs):
            if path == self.opts.import_workdir:
                return mock.Mock(st_dev=foreign_dev)
            return real_stat(path, *args, **kwargs)

        with (
            mock.patch(f"{MODULE_REF}.os.stat", side_effect=fake_stat),
            pytest.raises(PackageImportException),
        ):
            _check_import_workdir(self.opts)

    def test_import_workdir_not_writable(self):
        # a workdir which the copr-dist-git user can not create (e.g.
        # configured onto the lookaside volume without being pre-created)
        # fails the import cleanly — as an error reported back to the
        # frontend, instead of the worker dying without any report
        with mock.patch(f"{MODULE_REF}.os.makedirs") as mc_makedirs:
            mc_makedirs.side_effect = PermissionError(13, "Permission denied")
            with mock.patch(f"{MODULE_REF}.setup_git_repo") as mc_setup:
                with pytest.raises(PackageImportException):
                    import_package(self.opts, 'somenamespace', ['f25'],
                                   'some_srpm_path', 'pkg_name')
                assert mc_setup.called

    def test_import_workdir_not_writable_for_mkdtemp(self):
        # the workdir exists and is fine, but a directory can not be
        # created in it (e.g. wrong ownership) — same clean failure
        # reported back to frontend as above
        os.makedirs(self.opts.import_workdir)
        with mock.patch(f"{MODULE_REF}.tempfile.mkdtemp") as mc_mkdtemp:
            mc_mkdtemp.side_effect = PermissionError(13, "Permission denied")
            with mock.patch(f"{MODULE_REF}.setup_git_repo") as mc_setup:
                with pytest.raises(PackageImportException):
                    import_package(self.opts, 'somenamespace', ['f25'],
                                   'some_srpm_path', 'pkg_name')
                assert mc_setup.called

    def test_import_package(self, mc_pyrpkg_commands, mc_helpers, mc_shutil,
                            mc_sync_branch, mc_setup_git_repo, mc_refresh_cgit_listing):
        mc_cmd = MagicMock()
        mc_pyrpkg_commands.return_value = mc_cmd
        mc_cmd.commithash = '1234'

        namespace = 'somenamespace'
        branches = ['f25', 'f26']
        result = import_package(self.opts, namespace, branches,
                'some_srpm_path', 'pkg_name')
        expected_result = Munch({
            'branch_commits': {'f26': '1234', 'f25': '1234'},
            'reponame': 'somenamespace/pkg_name',
        })
        assert (result == expected_result)

        mc_cmd.push.side_effect = rpkgError
        result = import_package(self.opts, namespace, branches, 'some_srpm_path', 'pkg_name')
        expected_result = Munch({
            'branch_commits': {},
            'reponame': 'somenamespace/pkg_name',
        })
        assert (result == expected_result)


    def test_setup_git_repo(self, mc_subprocess_check_output):
        reponame = 'foo'
        branches = ['f25', 'f26']
        setup_git_repo(reponame, branches)
        mc_subprocess_check_output.assert_has_calls([
            mock.call([distgit_cmd_path('setup_git_package'), 'foo'],
                      stderr=-2, encoding='utf-8'),
            mock.call([distgit_cmd_path('mkbranch'), 'f25', 'foo'],
                      stderr=-2, encoding='utf-8'),
            mock.call([distgit_cmd_path('mkbranch'), 'f26', 'foo'],
                      stderr=-2, encoding='utf-8'),
            mock.call(['copr-dist-git-refresh-cgit', 'foo'],
                      stderr=-2, encoding='utf-8'),
        ], any_order=True)


    def test_refresh_cgit_listing(self, mc_subprocess_check_output):
        refresh_cgit_listing()
        mc_subprocess_check_output.assert_has_calls([
            mock.call(['copr-dist-git-refresh-cgit'],
                      stderr=-2, encoding='utf-8'),
        ], any_order=True)
