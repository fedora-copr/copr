# coding: utf-8

import errno
import hashlib
import os

from unittest import mock
from unittest.mock import MagicMock

import pytest
from pyrpkg import rpkgError
from pyrpkg.errors import AlreadyUploadedError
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

    def _make_source(self, content):
        """
        Create a source file to be uploaded, and return
        (source_path, filehash).
        """
        filename = "source"
        source_path = os.path.join(self.tmp_dir_name, filename)
        with open(source_path, "wb") as handle:
            handle.write(content)
        return source_path, hashlib.md5(content).hexdigest()

    def _target_path(self, reponame, filename, filehash):
        return "/".join([
            self.lookaside_location, reponame, filename, filehash, filename
        ])

    def test_my_upload(self):
        # even a larger file must be uploaded flawlessly (bit-to-bit)
        content = os.urandom(300 * 1024)
        source_path, filehash = self._make_source(content)
        # the mode of files extracted from SRPMs is unpredictable
        os.chmod(source_path, 0o600)

        reponame = self.PROJECT_NAME
        target = self._target_path(reponame, "source", filehash)
        assert not os.path.exists(target)
        my_upload = my_upload_fabric(self.opts)
        my_upload("", reponame, source_path, filehash)

        # the file was published to the lookaside cache by a hard-link,
        # bit-to-bit the same, and the source file is kept in place
        assert os.path.isfile(source_path)
        assert os.path.isfile(target)
        # the same inode, not a copy
        assert os.stat(source_path).st_ino == os.stat(target).st_ino
        with open(target, "rb") as handle:
            uploaded = handle.read()
        assert uploaded == content
        assert hashlib.md5(uploaded).hexdigest() == filehash
        # the lookaside web server must be able to read it
        assert os.stat(target).st_mode & 0o777 == 0o644

    def test_my_upload_cross_device(self):
        # my_upload() moves the file to the cache by a hard-link, so the
        # temporary directory with the sources extracted from the SRPM
        # must be on the same filesystem as the lookaside cache (see the
        # lookaside_location documentation).  A cross-device link fails
        # loudly instead of falling back to a non-atomic copy.
        content = b"1"
        source_path, filehash = self._make_source(content)

        reponame = self.PROJECT_NAME
        target = self._target_path(reponame, "source", filehash)
        destination_dir = os.path.dirname(target)
        my_upload = my_upload_fabric(self.opts)

        with mock.patch(f"{MODULE_REF}.os.link") as mc_link:
            mc_link.side_effect = OSError(errno.EXDEV, "Invalid cross-device link")
            with pytest.raises(OSError):
                my_upload("", reponame, source_path, filehash)

        # nothing was published, and the source file is kept
        assert not os.path.exists(target)
        assert os.listdir(destination_dir) == []
        assert os.path.isfile(source_path)

    def test_my_upload_already_published(self):
        # an already published file is kept as-is, and the callback
        # raises so that pyrpkg knows the source is in the cache already
        content = b"1"
        source_path, filehash = self._make_source(content)

        reponame = self.PROJECT_NAME
        target = self._target_path(reponame, "source", filehash)
        destination_dir = os.path.dirname(target)
        my_upload = my_upload_fabric(self.opts)
        my_upload("", reponame, source_path, filehash)

        # Simulate a new import of the very same SRPM:  the sources are
        # extracted into a NEW file (a new inode).  Simply re-writing
        # the source in place would not work — source and the published
        # entry are the same inode, connected by the hard link.
        os.unlink(source_path)
        with open(source_path, "wb") as handle:
            handle.write(content)

        published_ino = os.stat(target).st_ino
        with pytest.raises(AlreadyUploadedError):
            my_upload("", reponame, source_path, filehash)

        # the already published entry was kept as-is, and no temporary
        # file nor a partially written file is left behind
        assert os.stat(target).st_ino == published_ino
        with open(target, "rb") as handle:
            assert handle.read() == content
        assert os.path.isfile(source_path)
        assert os.listdir(destination_dir) == ["source"]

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
