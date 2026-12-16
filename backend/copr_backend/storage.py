"""
Support for various data storages, e.g. results directory on backend, Pulp, etc.
"""

# We should split this file and have one storage implementation per file
# pylint: disable=too-many-lines

import os
import gc
import time
from tempfile import TemporaryDirectory, NamedTemporaryFile
from concurrent.futures import ThreadPoolExecutor, as_completed
from urllib.request import urlretrieve
# We need to stop using the deprecated distutils module.
# See https://peps.python.org/pep-0632/
# As of Python 3.12, it doesn't even exist now, we just use an alias provided
# by python3-setutpools, see
# https://fedoraproject.org/wiki/Changes/Python3.12#The_Python_standard_library_distutils_module_will_be_removed
from distutils.dir_util import copy_tree  # pylint: disable=deprecated-module
from distutils.errors import DistutilsFileError # pylint: disable=deprecated-module
from copr_common.enums import StorageEnum, CreaterepoReason
from copr_common.lock import Lock
from copr_common.redis_helpers import get_redis_connection
from copr_common.request import RequestError, SafeRequest
from copr_backend.helpers import (
    build_chroot_log_name,
    call_copr_repo,
    ensure_dir_exists,
    ensure_dir_removed,
    silent_remove,
)
from copr_backend.pulp import PulpClient
from copr_backend.exceptions import CoprBackendError
from copr_backend.pulp_http_redirect import PulpHTTPRedirect
from .sign import resign_rpms_in_dir


REPO_TIMEOUT = 600  # seconds

def storage_for_job(job, opts, log):
    """
    Return an appropriate storage object for a given job
    """
    # pylint: disable=too-many-function-args
    return storage_for_enum(
        job.storage,
        job.project_owner,
        job.project_name,
        job.appstream,
        job.uses_devel_repo,
        # When building, we don't have to know if a project is persistent
        None,
        opts,
        log,
    )


def storage_for_enum(enum_value, owner, project, appstream,
                     devel, persistent, opts, log):
    """
    Return an appropriate `StorageEnum` value
    """
    args = [owner, project, appstream, devel, persistent, opts, log]
    if enum_value == StorageEnum.pulp:
        return PulpStorage(*args)
    return BackendStorage(*args)


class Storage:
    """
    Storage agnostic, high-level interface for storing and acessing our data
    """

    def __init__(self, owner, project, appstream, devel, persistent, opts, log):
        self.owner = owner
        self.project = project
        self.appstream = appstream
        self.devel = devel
        self.persistent = persistent
        self.opts = opts
        self.log = log

    def init_project(self, dirname, chroots, reason=None):
        """
        Make sure users can enable a DNF repository for the given chroots

        This function is called in various situations.
        Some of them you might not expect:

        1. A new project is created
        2. User clicks the "Regenerate" button in project overview
        3. The "manual createrepo" feature is toggled for the project
        4. A chroot is enabled for the project
        """
        raise NotImplementedError

    def upload_build_results(self, rpm_paths, chroot, max_workers=1, build_id=None):
        """
        Add results for a new build to the storage
        """

    def publish_repository(self, chroot, **kwargs):
        """
        Publish new build results in the repository

        See when we run createrepo
        https://docs.copr.fedorainfracloud.org/createrepo.html
        """
        raise NotImplementedError

    def delete_repository(self, chroot):
        """
        Delete a repository and all of its builds
        """
        raise NotImplementedError

    def delete_project(self, dirname):
        """
        Delete the whole project and all of its repositories and builds
        """
        raise NotImplementedError

    def delete_builds(self, dirname, chroot_builddirs, build_ids):
        """
        Delete multiple builds from the storage
        """
        raise NotImplementedError

    def repository_exists(self, dirname, chroot, baseurl):
        """
        Does a repository exist?
        """
        raise NotImplementedError

    def fork_project(self, src_fullname, dst_fullname, builds_map, createrepo=True):
        """
        Fork build results from one project to another
        """

    def find_build_results(self, results_dir):
        """
        Return a list of absolute paths of all RPMs within this directory.
        The results are returned in an undetermined order.
        """
        results = []
        for root, _, files in os.walk(results_dir):
            for name in files:
                if os.path.basename(root) == "prev_build_backup":
                    continue

                if not name.endswith(".rpm"):
                    continue

                path = os.path.join(root, name)
                results.append(path)
        return results

    def wait_for_repo(self, dirname, chroot, repo_id, baseurl):
        """
        Wait a while for initial createrepo, and eventually fail the build
        if the waiting is not successful.
        """
        waiting_since = time.time()
        while time.time() - waiting_since < REPO_TIMEOUT:
            if self.repository_exists(dirname, chroot, baseurl):
                return

            # Either (a) the very first copr-repo run in this chroot dir
            # is still running on background (or failed), or (b) we are
            # hitting the race condition between
            # 'rm -rf repodata && mv .repodata repodata' sequence that
            # is done in createrepo_c.  Try again after some time.
            self.log.info("Waiting for %s repository", repo_id)
            time.sleep(2)

        # This should never happen, but if yes - we need to debug
        # properly.  Give up waiting, and fail the build.  That should
        # motivate people to report bugs.
        raise CoprBackendError(
            "Giving up waiting for {0} repository, "
            "please try to manually regenerate the DNF repository "
            "(e.g. by 'copr-cli regenerate-repos <project_name>')"
            .format(repo_id)
        )

    def save_comps_xml(self, chroot, remote_comps_url):
        """
        Add `comps.xml` file to the repodata
        https://forge.fedoraproject.org/releng/fedora-comps.git
        """
        raise NotImplementedError

    def delete_comps_xml(self, chroot):
        """
        Delete `comps.xml` from the repodata
        """
        raise NotImplementedError


class BackendStorage(Storage):
    """
    Store build results in `/var/lib/copr/public_html/results/`
    """

    def init_project(self, dirname, chroots, reason=None):
        success = True
        for chroot in chroots:
            self.log.info("Creating repo for: %s/%s/%s",
                          self.owner, dirname, chroot)
            repo = os.path.join(self.opts.destdir, self.owner,
                                dirname, chroot)
            try:
                os.makedirs(repo)
                self.log.info("Empty repo so far, directory created")
            except FileExistsError:
                pass

            success &= call_copr_repo(repo, appstream=self.appstream,
                                      devel=self.devel,
                                      logger=self.log)
        return success

    def publish_repository(self, chroot, **kwargs):
        assert "chroot_dir" in kwargs
        assert "target_dir_name" in kwargs

        base_url = "/".join([self.opts.results_baseurl, self.owner,
                             self.project, chroot])

        self.log.info("Incremental createrepo run, adding %s into %s, "
                      "(auto-create-repo=%s)", kwargs["target_dir_name"],
                      base_url, not self.devel)
        return call_copr_repo(kwargs["chroot_dir"], devel=self.devel,
                              add=[kwargs["target_dir_name"]],
                              logger=self.log,
                              appstream=self.appstream)

    def delete_repository(self, chroot):
        chroot_path = os.path.join(
            self.opts.destdir, self.owner, self.project, chroot)

        self.log.info("Going to delete: %s", chroot_path)
        if not os.path.isdir(chroot_path):
            self.log.error("Directory %s not found", chroot_path)
            return
        ensure_dir_removed(chroot_path)

    def delete_project(self, dirname):
        path = os.path.join(self.opts.destdir, self.owner, dirname)
        if os.path.exists(path):
            self.log.info("Removing copr dir %s", path)
            ensure_dir_removed(path)

    def delete_builds(self, dirname, chroot_builddirs, build_ids):
        result = True
        for chroot, subdirs in chroot_builddirs.items():
            chroot_path = os.path.join(
                self.opts.destdir, self.owner, dirname, chroot)
            if not os.path.exists(chroot_path):
                self.log.error("%s chroot path doesn't exist", chroot_path)
                continue

            self.log.info("Deleting subdirs [%s] in %s",
                          ", ".join(subdirs), chroot_path)

            # Run createrepo first and then remove the files (to avoid old
            # repodata temporarily pointing at non-existing files)!
            # In srpm-builds we don't create repodata at all
            if chroot != "srpm-builds":
                repo = call_copr_repo(
                    chroot_path, delete=subdirs, devel=self.devel,
                    appstream=self.appstream, logger=self.log)
                if not repo:
                    result = False

            for build_id in build_ids or []:
                log_paths = [
                    os.path.join(chroot_path, build_chroot_log_name(build_id)),
                    # we used to create those before
                    os.path.join(chroot_path, 'build-{}.rsync.log'.format(build_id)),
                    os.path.join(chroot_path, 'build-{}.log'.format(build_id))]
                for log_path in log_paths:
                    try:
                        os.unlink(log_path)
                    except OSError:
                        self.log.debug("can't remove %s", log_path)
        return result

    def repository_exists(self, dirname, chroot, baseurl):
        repodata = os.path.join(self.opts.destdir, self.owner, dirname,
                                chroot, "repodata", "repomd.xml")
        self.log.info("Checking that %s exists", repodata)
        return os.path.exists(repodata)

    def fork_project(self, src_fullname, dst_fullname, builds_map, createrepo=True):
        dst_owner, dst_project = dst_fullname.split("/")
        old_path = os.path.join(self.opts.destdir, src_fullname)
        new_path = os.path.join(self.opts.destdir, dst_fullname)

        if not os.path.exists(old_path):
            self.log.info("Source copr directory doesn't exist: %s", old_path)
            return False

        for chroot, src_dst_dir in builds_map.items():
            for old_dir_name, new_dir_name in src_dst_dir.items():
                src_dir, dst_dir = old_dir_name, new_dir_name

                if not src_dir or not dst_dir:
                    continue

                self._fork_build(
                    chroot,
                    old_path,
                    new_path,
                    src_dir,
                    dst_dir,
                    dst_owner,
                    dst_project,
                )

            if chroot == "srpm-builds":
                continue

            new_chroot_path = os.path.join(new_path, chroot)
            ensure_dir_exists(new_chroot_path, self.log)

            if createrepo and not call_copr_repo(new_chroot_path, logger=self.log):
                return False
        return True

    def _fork_build(self, chroot, old_path, new_path, src_dir, dst_dir, dst_owner, dst_project):
        # pylint: disable=too-many-positional-arguments
        old_chroot_path = os.path.join(old_path, chroot)
        new_chroot_path = os.path.join(new_path, chroot)

        src_path = os.path.join(old_chroot_path, src_dir)
        dst_path = os.path.join(new_chroot_path, dst_dir)

        ensure_dir_exists(dst_path, self.log)

        try:
            copy_tree(src_path, dst_path)
        except DistutilsFileError as e:
            self.log.error(str(e))
            return None

        resign_rpms_in_dir(dst_owner, dst_project, dst_path, chroot, self.opts, self.log)

        self.log.info("Forked build %s as %s", src_path, dst_path)
        return new_chroot_path

    def save_comps_xml(self, chroot, remote_comps_url):
        destdir = os.path.join(self.opts.destdir, self.owner, self.project, chroot)
        ensure_dir_exists(destdir, self.log)
        local_comps_path = os.path.join(destdir, "comps.xml")
        try:
            urlretrieve(remote_comps_url, local_comps_path)
            self.log.info("saved comps.xml for %s/%s/%s from %s ",
                          self.owner, self.project, chroot, remote_comps_url)
            return self.init_project(
                self.project,
                [chroot],
                reason=CreaterepoReason.comps,
            )
        except (OSError, ValueError):
            self.log.exception("Failed to update comps from %s at location %s",
                               remote_comps_url, local_comps_path)
            return False

    def delete_comps_xml(self, chroot):
        destdir = os.path.join(self.opts.destdir, self.owner, self.project, chroot)
        local_comps_path = os.path.join(destdir, "comps.xml")
        silent_remove(local_comps_path)
        self.log.info("deleted comps.xml for %s/%s/%s from %s",
                      self.owner, self.project, chroot, local_comps_path)
        return self.init_project(
            self.project,
            [chroot],
            reason=CreaterepoReason.comps,
        )


class PulpStorage(Storage):
    """
    Store build results in Pulp
    """
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.client = PulpClient.create_from_config_file(log=self.log, opts=self.opts)
        self._redis_conn = get_redis_connection(self.opts)
        self._lock = Lock(self._redis_conn, self.log)

    def init_project(self, dirname, chroots, reason=None):
        """
        Make sure users can enable a DNF repository for all the given
        project chroots.

        Every repository and distribution creation in Pulp is a background
        task that takes a couple of seconds to finish.  When a project with
        many chroots is created, waiting for the tasks per-chroot takes a
        very long time, and the build tasks may hit the wait-for-repo
        timeout (see REPO_TIMEOUT) and fail even before we create all the
        repositories.  Therefore we submit the requests for all the chroots
        at once, and wait for the corresponding tasks only once per batch.
        """
        repository_hrefs = self._create_repositories(dirname, chroots)
        self._create_distributions(dirname, repository_hrefs)

        # The "manual createrepo" feature needs a per-chroot care (querying
        # publications, waiting for other repositories, etc), and it is rarely
        # used.  We only batch the update tasks, not those queries.
        self._update_distributions(dirname, repository_hrefs, reason)

        # And finally, publish the repositories (create their initial,
        # empty publications) in one batch, so that they are servable
        # through the distributions
        try:
            self.client.deliver_and_wait(
                [self.client.publish(href) for href in repository_hrefs.values()])
        finally:
            # The publication may time out, but it possibly finishes later
            # in Pulp, and the repositories and distributions exist already.
            # Make sure the requests are redirected to Pulp even then.
            redirect = PulpHTTPRedirect(lock=self._lock)
            redirect.add(self.owner, self.project)
        return True

    def _create_repositories(self, dirname, chroots):
        """
        Create the Pulp repositories that don't exist yet, and return the
        {chroot: repository_href} mapping.
        """
        repository_hrefs = {}
        create_requests = []
        for chroot in chroots:
            repository_name = self._repository_name(chroot, dirname)
            response = self.client.get_repository(repository_name)
            results = response.json()["results"]
            if results:
                # When a repository is mentioned in other endpoints, it needs to be
                # mentioned by its href, not name
                repository_hrefs[chroot] = results[0]["pulp_href"]
                continue
            create_requests.append((chroot, self.client.create_repository(
                repository_name, persistent=self.persistent)))

        # A concurrent Createrepo Action for the same project may create
        # the same repositories in the meantime — the backend runs
        # multiple action workers in parallel, and several frontend events
        # enqueue such an action (a new project, an enabled chroot,
        # a new CoprDir, the auto_createrepo toggle).  Tolerate that —
        # the repositories exist either way.
        created = self.client.deliver_and_wait(
            [request for _, request in create_requests], exist_ok=True)

        for (chroot, _request), result in zip(create_requests, created):
            if result and "created_resources" in result:
                # A finished task, take the href from its result and avoid
                # querying Pulp for the repository once more
                repository_hrefs[chroot] = result["created_resources"][0]
            else:
                # None means a duplicate creation tolerated by exist_ok
                repository_hrefs[chroot] = self._get_repository(chroot, dirname)
        return repository_hrefs

    def _create_distributions(self, dirname, repository_hrefs):
        """
        Create the Pulp distributions that don't exist yet.
        """
        create_requests = []
        for chroot, repository_href in repository_hrefs.items():
            distribution_name = self._distribution_name(chroot, dirname)
            response = self.client.get_distribution(distribution_name)
            if response.json()["results"]:
                continue
            create_requests.append(self.client.create_distribution(
                distribution_name, repository_href,
                content_guard=self.opts.pulp_content_guard))
        # Tolerate the distributions created by a concurrent action,
        # see _create_repositories
        self.client.deliver_and_wait(create_requests, exist_ok=True)

    def _update_distributions(self, dirname, repository_hrefs, reason):
        """
        Update the Pulp distributions of the given chroots according to the
        "manual createrepo" feature.  Nothing to do for the common reasons
        (project creation, new chroot, etc).

        The update tasks are submitted as one batch.
        """
        update_requests = []
        for chroot, repository_href in repository_hrefs.items():
            public_distribution_name = self._distribution_name(
                chroot, dirname, devel=False)
            devel_distribution_name = self._distribution_name(
                chroot, dirname, devel=True)

            # If a project enabled the manual createrepo mode, we need to create a
            # devel distribution to be consumed by other builds within the project
            if self.devel:
                baseurl = "{0}/{1}/".format(
                    self.opts.pulp_content_url,
                    public_distribution_name,
                )
                self.wait_for_repo(dirname, chroot, "copr_base", baseurl)

                response = self.client.get_publication(repository_href)
                publication = response.json()["results"][0]["pulp_href"]
                public_distribution = self._get_distribution(chroot, dirname, devel=False)
                update_requests.append(self.client.update_distribution(
                    public_distribution, publication=publication))

            # We want to disable the manual createrepo feature on a project
            elif reason == CreaterepoReason.manual_createrepo_toggle:
                public_distribution = self._get_distribution(chroot)
                update_requests.append(self.client.update_distribution(
                    public_distribution, repository=repository_href))

            # The "Regenerate" button was clicked for a manual createrepo project.
            # We want to copy packages from the devel repo to the public repo.
            # Or more precisely, point the public distribution to
            # the same publication as the devel distribution points to.
            #
            # A note regarding implementation:
            # It is weird to do this in the `init_project` method, pointing to the
            # fact that our abstractions are probably wrong and should be fixed.
            # We have the `publish_repository` method which is called after a build
            # is finished. We don't want to copy the packages there. This
            # `init_project` method is called when a project is created (for which
            # the copying does nothing) but also when a "Regenerate" button is
            # clicked (for which we copy the data). We should probably separate
            # these two concepts.
            elif reason == CreaterepoReason.manual_createrepo_event:
                response = self.client.get_publication(repository_href)
                publication = response.json()["results"][0]["pulp_href"]
                public_distribution = self._get_distribution(chroot, full=True)

                # Only update the Pulp distribution if the project uses the manual
                # createrepo feature. If not, do nothing.
                # We cannot rely on the `self.devel` option because doesn't say
                # anything about the project setting of the feature, it only says
                # that the current action should affect the public repository. If
                # the distribution points to a publication, than the project uses
                # manual createrepo, if it points to a repository, it is a normal
                # project.
                if public_distribution["publication"]:
                    self.log.info(
                        "Pointing %s to the same publication as %s which is %s",
                        public_distribution_name,
                        devel_distribution_name,
                        publication,
                    )
                    update_requests.append(self.client.update_distribution(
                        public_distribution["pulp_href"],
                        publication=publication))

        if update_requests:
            self.client.deliver_and_wait(update_requests)

    def upload_rpm(self, path, labels):
        """
        Add an RPM to the storage
        """
        i = 1
        while True:
            try:
                response = self.client.create_content(path, labels)
                if response.ok:
                    return response
                self.log.error(
                    "Unsuccessful response when creating Pulp content for "
                    "%s, %s %s (attempt #%s)",
                    path, response.reason, response.text, i,
                )
            except RequestError as ex:
                self.log.error(
                    "Failed to create Pulp content for: %s, %s %s (attempt #%s)",
                    path, ex.response.reason, ex.response.text, i,
                )
                # We need to explicitly the force garbage collector to run
                # right now, otherwise we will leak a lot of memory by trying
                # to upload the (large) file again and again. Which means
                # reading it again and again. Not sure why the previous memory
                # couldn't be re-used and not sure why the garbage collector
                # doesn't free it automatically. It doesn't though, this fixes
                # a real memory leak that led to the process being OOM-killed.
                gc.collect()
            i += 1

    def upload_build_results(self, rpm_paths, chroot, max_workers=1, build_id=None):
        futures = {}
        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            for path in rpm_paths:
                labels = {"build_id": build_id, "chroot": chroot}
                futures[executor.submit(self.upload_rpm, path, labels)] = path

            failed_uploads = []
            exceptions = []
            uploaded = {}
            for i, future in enumerate(as_completed(futures), start=1):
                filepath = futures[future]
                try:
                    response = future.result()
                    if response.ok:
                        data = response.json()
                        uploaded[os.path.basename(filepath)] = {
                            "build_id": build_id,
                            "path": filepath,
                            "pulp_href": data.get("pulp_href"),
                            "prn": data.get("prn"),
                        }
                        self.log.info(
                            "[%s/%s] Uploaded to Pulp: %s",
                            i, len(futures), filepath,
                        )
                    else:
                        failed_uploads.append(filepath)
                except RuntimeError as exc:
                    exceptions.append(f"{filepath} generated an exception: {exc}")

            if failed_uploads:
                raise CoprBackendError(
                    "Pulp uploads of  {0} failed.".format(failed_uploads))
            if exceptions:
                raise CoprBackendError(f"Exceptions encountered: {exceptions}")

            return uploaded

    def _cleanup_backend_storage(self, chroot_dir):
        """
        We know we upload stuff to PULP for given chroot, hence there's no need
        to keep (some) data on our backend.

        Chroot dir format needs to look like:
        /var/lib/copr/public_html/results/owner/copr-dir-name/fedora-rawhide-x86_64
        """
        ensure_dir_removed(os.path.join(chroot_dir, "repodata"))
        ensure_dir_removed(os.path.join(chroot_dir, "devel", "repodata"))

    def create_repository_version(self, dirname, chroot, package_hrefs_or_prns):
        """
        Create a new repository version by adding a list of RPMs to the latest repository version.
        Return the publication href, or None when no href is available.
        """

        # Perform backend cleanup whenever new Pulp content is created.  This
        # ensures that metadata is cleared for newly migrated projects, as well
        # as for previously migrated projects that persistently retain stale
        # metadata.  https://github.com/fedora-copr/copr/issues/4209
        chroot_dir = os.path.join(self.opts.destdir, self.owner, dirname, chroot)
        self._cleanup_backend_storage(chroot_dir)

        repository = self._get_repository(chroot, dirname)
        return self.client.add_content(repository, package_hrefs_or_prns)

    def publish_repository(self, chroot, **kwargs):
        # Publishing occurs after each repository version is created.
        return True

    def delete_repository(self, chroot):
        repository = self._get_repository(chroot)
        distribution = self._get_distribution(chroot)
        self.log.info("Removing Pulp repository and distribution for %s",
                       chroot)
        self.client.deliver_and_wait([
            self.client.delete_distribution(distribution),
        ])
        self.client.deliver_and_wait([
            self.client.delete_repository(repository),
        ])

    def delete_project(self, dirname):
        prefix = "{0}/{1}/".format(self.owner, dirname)
        response = self.client.list_distributions(prefix)
        distributions = response.json()["results"]
        dist_requests = []
        repo_requests = []
        for distribution in distributions:
            self.log.info("Removing Pulp distribution for %s",
                          distribution["name"])
            dist_requests.append(
                self.client.delete_distribution(distribution["pulp_href"]))
            if distribution["repository"]:
                self.log.info("Removing Pulp repository for %s",
                              distribution["name"])
                repo_requests.append(
                    self.client.delete_repository(distribution["repository"]))
        self.client.deliver_and_wait(dist_requests)
        self.client.deliver_and_wait(repo_requests)
        redirect = PulpHTTPRedirect(lock=self._lock)
        redirect.remove(self.owner, dirname)

    def delete_builds(self, dirname, chroot_builddirs, build_ids):
        # pylint: disable=too-many-locals
        result = True
        for chroot, subdirs in chroot_builddirs.items():
            # We don't upload results of source builds to Pulp
            if chroot == "srpm-builds":
                continue

            chroot_path = os.path.join(
                self.opts.destdir, self.owner, dirname, chroot)
            if not os.path.exists(chroot_path):
                self.log.error("%s chroot path doesn't exist", chroot_path)

            repository = self._get_repository(chroot, dirname)

            # A user could have disabled the entire chroot from their project
            if not repository:
                self.log.info(
                    "Skipping, repository %s/%s/%s doesn't exist",
                    self.owner, dirname, chroot,
                )
                continue

            # Find the RPMs by list of build ids
            content_response = self.client.get_content(build_ids, fields=["prn"])
            list_of_prns = [package["prn"] for package in content_response.json()["results"]]

            dirs_to_delete = [os.path.join(chroot_path, subdir)
                              for subdir in subdirs]
            self.client.delete_content(repository, list_of_prns,
                                       dirs_to_delete=dirs_to_delete)
            self.log.info("Deleted resources: %s", list_of_prns)
        return result

    def repository_exists(self, dirname, chroot, baseurl):
        repodata = "{0}/repodata/repomd.xml".format(baseurl)
        self.log.info("Checking that %s exists", repodata)
        try:
            SafeRequest().get(repodata)
        except RequestError:
            return False
        return True

    def fork_project(self, src_fullname, dst_fullname, builds_map, createrepo=True):
        _dst_owner, dst_project = dst_fullname.split("/")

        # Forking doesn't support CoprDirs yet. For now, let's assume
        # all builds are in the main CoprDir.
        # See https://github.com/fedora-copr/copr/issues/3820
        dst_dirname = dst_project
        failed = False

        for chroot, src_dst_dir in builds_map.items():
            # It should be a dirname here but since forking CoprDirs is not
            # supported yet, we pass the project name
            # See https://github.com/fedora-copr/copr/issues/3820
            self.init_project(dst_project, [chroot])

            hrefs = []
            for old_dir_name, new_dir_name in src_dst_dir.items():
                src_dir, dst_dir = old_dir_name, new_dir_name
                if not src_dir or not dst_dir:
                    continue

                src_build_id = int(src_dir.split("-")[0])
                dst_build_id = int(dst_dir.split("-")[0])

                try:
                    build_hrefs = self._fork_build(
                        src_build_id,
                        dst_build_id,
                        src_fullname.split("/")[0],
                        src_fullname.split("/")[1],
                        dst_fullname.split("/")[0],
                        dst_fullname.split("/")[1],
                        chroot,
                        dst_dir,
                    )
                except RequestError:
                    failed = True
                    continue

                hrefs.extend(build_hrefs)

            # Create only one repository version for all the forked builds in
            # this chroot, creating it per-build is needlessly expensive.
            if hrefs:
                self.create_repository_version(dst_dirname, chroot, hrefs)

            if createrepo:
                repository = self._get_repository(chroot)
                self.client.deliver_and_wait([
                    self.client.publish(repository),
                ])

        return not failed

    def _resign_pulp_build(self, fullname, build_id, chroot, workdir,
                           sign_owner, sign_project, upload_build_id):
        # pylint: disable=too-many-positional-arguments
        """
        Download the RPMs of a build from Pulp, (re-)sign them with the key
        of SIGN_OWNER/SIGN_PROJECT, and upload them back as new Pulp content.
        Return an (old_hrefs, new_hrefs) tuple where old_hrefs are the content
        units replaced by new_hrefs; both lists are empty when the build has
        no RPMs (e.g. a build in a CoprDir).  Raise RequestError when an RPM
        fails to download.

        Don't use /tmp for the temporary copy of the RPMs, it is typically a
        small (or even memory-backed) filesystem while builds can be huge.
        The caller is responsible for providing a WORKDIR on a large
        persistent storage.
        """
        ensure_dir_exists(workdir, self.log)

        with TemporaryDirectory(prefix=".copr-resign-", dir=workdir) as tmp:
            response = self.client.get_content(
                [build_id],
                chroot,
                fields=["location_href", "pulp_href"],
            )
            rpms = response.json()["results"]
            old_hrefs = []
            for rpm in rpms:
                filename = rpm["location_href"]
                # Pulp publishes the packages into lower-cased single-letter
                # subdirectories, so e.g. Foo-7.0.1-1.x86_64.rpm lives in
                # Packages/f/ — not in Packages/F/.
                url = "{0}/{1}/{2}/Packages/{3}/{4}".format(
                    self.opts.pulp_content_url,
                    fullname,
                    chroot,
                    filename[0].lower(),
                    filename,
                )

                try:
                    self.log.info("Downloading %s", url)
                    response = SafeRequest(timeout=60).get(url)
                    path = os.path.join(tmp, os.path.basename(url))
                    with open(path, "wb") as fp:
                        fp.write(response.content)
                except RequestError as ex:
                    # The package was likely in a CoprDir and forking supports only
                    # main CoprDirs now. This check could be improved though.
                    if ex.response is not None and ex.response.status_code == 404:
                        self.log.error("Not found %s", url)
                        continue

                    self.log.error("Failed to download %s because %s", url, ex)
                    raise
                old_hrefs.append(rpm["pulp_href"])

            # It is possible we didn't download any RPMs. That would be the
            # case for builds in CoprDirs.
            if not os.listdir(tmp):
                return [], []

            resign_rpms_in_dir(
                sign_owner,
                sign_project,
                tmp,
                chroot,
                self.opts,
                self.log,
            )
            rpms = self.find_build_results(tmp)
            result = self.upload_build_results(
                rpms,
                chroot,
                build_id=upload_build_id,
            )
            new_hrefs = [x["pulp_href"] for x in result.values()]

        return old_hrefs, new_hrefs

    def _fork_build(self, src_build_id, dst_build_id, src_owner, src_project,
                    dst_owner, dst_project, chroot, dst_dir):
        # pylint: disable=too-many-positional-arguments
        """
        Fork RPMs of a single build and upload them to Pulp.  Return the list
        of uploaded ``pulp_href`` values (empty when the build has no RPMs),
        the caller is responsible for creating a repository version from
        them.  Raise RequestError when an RPM fails to download.
        """
        workdir = os.path.join(self.opts.destdir, dst_owner, dst_project,
                               chroot, dst_dir)
        _replaced_hrefs, hrefs = self._resign_pulp_build(
            "{0}/{1}".format(src_owner, src_project),
            src_build_id,
            chroot,
            workdir,
            dst_owner,
            dst_project,
            dst_build_id,
        )
        self.log.info("Forked Pulp build %s as %s", src_build_id, dst_build_id)
        return hrefs

    def resign_builds(self, dirname, chroot):
        """
        Re-sign all the Pulp-hosted RPMs in this chroot of this project with
        the project's key (e.g. after the project started to share a GPG key
        with another project).  The RPMs are downloaded from Pulp, re-signed
        and uploaded back as new content, and the old content is removed from
        the repository.  Return the list of build IDs that failed to re-sign.

        The builds to re-sign are enumerated from the Pulp repository itself
        because for the Pulp-hosted projects we can't rely on the local
        results directory to contain all the build directories.

        Raise CoprBackendError when signing is disabled on this backend —
        the RPMs would be re-published unsigned (resign_rpms_in_dir drops
        the old signatures even when it can't add new ones).
        """
        if not self.opts.do_sign:
            raise CoprBackendError(
                "Refusing to re-sign {0}/{1}/{2} in Pulp with signing "
                "disabled (do_sign=false in the backend config)".format(
                    self.owner, dirname, chroot))

        chroot_dir = os.path.join(self.opts.destdir, self.owner, dirname, chroot)
        fullname = "{0}/{1}".format(self.owner, dirname)

        repository = self._get_repository(chroot, dirname)
        build_ids = self.client.get_build_ids(repository)

        to_add, to_remove, failed_builds = [], [], []
        for build_id in build_ids:
            try:
                old_hrefs, new_hrefs = self._resign_pulp_build(
                    fullname, build_id, chroot, chroot_dir,
                    self.owner, self.project, build_id)
            except RequestError:
                self.log.error("Failed to re-sign build %s in %s",
                               build_id, chroot)
                failed_builds.append(build_id)
                continue
            to_remove.extend(old_hrefs)
            to_add.extend(new_hrefs)

        if not to_add:
            self.log.info("No RPMs to re-sign in Pulp in %s/%s/%s",
                          self.owner, dirname, chroot)
            return failed_builds

        # Remove the (stale) local metadata, if any, for the very same reason
        # as create_repository_version() does.
        self._cleanup_backend_storage(chroot_dir)

        repository = self._get_repository(chroot, dirname)
        self.client.modify_content(repository, to_add, to_remove)

        # Projects with the manual createrepo feature have their public
        # distribution pointed to a fixed publication, so the repository
        # version created above is not yet visible in the public repository.
        # Point the distribution to the newly created publication, the same
        # way the "Regenerate" action does.
        publication = self.client.get_publication(repository)\
            .json()["results"][0]["pulp_href"]
        public_distribution = self._get_distribution(chroot, dirname, full=True)
        if public_distribution["publication"]:
            self.log.info("Pointing %s to publication %s",
                          self._distribution_name(chroot, dirname, devel=False),
                          publication)
            self.client.deliver_and_wait([
                self.client.update_distribution(
                    public_distribution["pulp_href"],
                    publication=publication),
            ])

        self.log.info("Re-signed %s RPMs in Pulp in %s/%s/%s",
                      len(to_add), self.owner, dirname, chroot)
        return failed_builds

    def save_comps_xml(self, chroot, remote_comps_url):
        repository = self._get_repository(chroot)
        with NamedTemporaryFile(suffix="-comps.xml") as tmp:
            try:
                urlretrieve(remote_comps_url, tmp.name)
                self.client.deliver_and_wait([
                    self.client.upload_comps_xml(repository, tmp.file),
                ])
                # This needs to be in a separate deliver_and_wait otherwise
                # it could cause race conditions when the publish happens
                # before the `comps.xml` is uploaded.
                self.client.deliver_and_wait([
                    self.client.publish(repository),
                ])
                return True
            except (RuntimeError, OSError, ValueError) as ex:
                self.log.error("Failed to download comps from frontend: %s", ex)
                return False

    def delete_comps_xml(self, chroot):
        repository = self._get_repository(chroot)
        response = self.client.list_comps(repository)
        pulp_hrefs = [x["pulp_href"] for x in response.json()["results"]]
        return self.client.delete_content(repository, pulp_hrefs)

    def _repository_name(self, chroot, dirname=None):
        return "/".join([
            self.owner,
            dirname or self.project,
            chroot,
        ])

    def _distribution_name(self, chroot, dirname=None, devel=None):
        # On backend we use /devel but in Pulp we cannot create subdirectories
        repository = self._repository_name(chroot, dirname)
        if devel is None:
            devel = self.devel
        if devel:
            return f"{repository}-devel"
        return repository

    def _get_repository(self, chroot, dirname=None):
        name = self._repository_name(chroot, dirname)
        response = self.client.get_repository(name)
        repositories = response.json()["results"]
        if not repositories:
            return None
        href = repositories[0]["pulp_href"]
        self.log.info("Got repo href: %s", href)
        return href

    def _get_distribution(self, chroot, dirname=None, devel=None, full=False):
        if devel is None:
            devel = self.devel
        name = self._distribution_name(chroot, dirname, devel=devel)
        response = self.client.get_distribution(name)
        result = response.json()["results"][0]
        return result if full else result["pulp_href"]
