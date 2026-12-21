"""
This function auto-updates the app using a git repository.
This will only work, if the app was checked-out via git (and not downloaded).

An update installs the newest release whose tag is signed by a key the installed version trusts
(utils/signed_releases.py) - not whatever the branch points to. A task signature only says that the hub asked for an
update, and the connection to GitHub only says that GitHub answered: whoever could push to the repository, or answer
in GitHub's place, would otherwise be running code on every Core that updates. config.VERIFY_UPDATE_SIGNATURE switches
this off for development, and the updater then follows the branch of the checkout.
"""
import os
import shlex
import subprocess
import sys
import logging
from dataclasses import dataclass, field
from pathlib import Path

# Internal imports
import config
import data_layer
import main
import utils.signed_releases

logger = logging.getLogger(config.APP_NAME.lower() + '.' + __name__)
"""The logger instance."""

# Third party imports.
try:
    import git
except Exception:
    logger.error("Git is not installed. Please install git to use the update functionality.")
    git = None


def restart_arguments() -> list[str]:
    """
    The arguments the application is started again with: the interpreter, and what it was started with. The script is
    named without its folder, since that folder is the working directory of the app (see main.py).

    On Windows each of them is quoted where it needs to be. A Windows process is not handed a list of
    arguments but one command line, which os.execv builds by joining the arguments with spaces - as they
    are, without quoting them. An interpreter below 'C:\\Program Files' or any other folder with a space in
    its name would be split in two that way, and the application would not start again.

    :returns: The arguments for os.execv.
    """
    arguments = [sys.executable, os.path.basename(sys.argv[0]), *sys.argv[1:]]
    if sys.platform == "win32":
        return [subprocess.list2cmdline([argument]) for argument in arguments]
    return arguments


def restart_application():
    """
    Restarts the application.
    """
    logger.info("Restarting application...")
    main.exit_handler()
    os.execv(sys.executable, restart_arguments())


def trust_repository():
    """
    Tell git that the repository of the app, and the one of its interface submodule, may be used by this user.

    Git refuses a repository whose folder belongs to somebody else ("detected dubious ownership"): one found by
    accident, in a folder another user can write to, could carry a configuration or hooks that run commands as
    whoever calls git there. An installation shared by several Windows users is exactly that - it belongs to the
    one who installed it, or to the Administrators group -, so git refuses it to everybody else.

    This repository is no accident, though. The app is executing the code in this folder already, so whoever can
    write to its .git can as well write to its Python files: trusting the one adds nothing to what running the
    other gives away.

    The exception is made in the environment of this process (GIT_CONFIG_COUNT and its keys), which every git it
    starts inherits - also the ones git starts itself, inside the submodule. Nothing is written to the git
    configuration of the user, where git's own advice (`git config --global --add safe.directory`) would put it for
    every program, and for good. Git honours safe.directory from the environment as of 2.38; an older one refuses
    as before. Entries that are already there, from whoever started the app or from an earlier call, are kept.
    """
    root = Path("..").resolve()
    count = int(os.environ.get("GIT_CONFIG_COUNT") or 0)
    entries = {(os.environ.get(f"GIT_CONFIG_KEY_{index}"), os.environ.get(f"GIT_CONFIG_VALUE_{index}"))
               for index in range(count)}
    # The submodule is a repository of its own to git, which asks who owns it separately.
    for directory in (root, root / "src" / "interface"):
        # With forward slashes on every platform, which is how git writes the path it compares this with.
        entry = ("safe.directory", directory.as_posix())
        if entry not in entries:
            os.environ[f"GIT_CONFIG_KEY_{count}"], os.environ[f"GIT_CONFIG_VALUE_{count}"] = entry
            count += 1
    os.environ["GIT_CONFIG_COUNT"] = str(count)


def _repository():
    """
    Open the repository of the app, for this user to use (see trust_repository).

    :returns: The repository in the parent directory of the working directory.
    """
    trust_repository()
    return git.Repo("..")


def find_file_by_filename(searched_file: str) -> str | None:
    """
    Finds a file by name in the parent directory.

    :param searched_file: Filename prefix to search for.
    :return: Absolute path or None.
    """
    parent_dir = "../"
    for filename in os.listdir(parent_dir):
        if filename.startswith(searched_file):
            return os.path.abspath(os.path.join(parent_dir, filename)).replace("\\", "/").strip()
    return None


def folder_exists_and_empty(path: str) -> bool:
    """
    Checks if a folder exists and is empty.

    :param path: Folder path.
    :return: True if exists and empty.
    """
    p = Path(path)
    return p.is_dir() and not any(p.iterdir())


def check_git_access_token() -> bool:
    """
    Validates git repo presence and access token.

    :return: True if valid.
    """
    repo_path = Path("../.git")
    token_file = find_file_by_filename("git_access_token")

    if not repo_path.is_dir():
        logger.error("No git repository found. Clone the project to use update functionality.")
        return False

    if not token_file:
        logger.error("You do not have a valid git access token for updating submodules (frontend and api). "
                     "If you have subscribed to a licence, "
                     "you can find your git access token in your account details. "
                     "If you do not have a git access token, please subscribe to a plan or contact: "
                     "{0}.".format(config.CONTACT))
        return False

    # Apply SSH key securely.
    try:
        os.chmod(token_file, 0o600)
    except Exception as e:
        logger.error("Could not prepare SSH key from git access token. Try to run app as root. Error was: {0}"
                     .format(str(e)), exc_info=config.EXC_INFO)
        return False
    # GitHub's published host keys as the only known hosts: trusting any server on first use - or, with /dev/null as
    # the known hosts, on every use - would make whoever could answer in GitHub's place GitHub.
    known_hosts = Path(config.GITHUB_KNOWN_HOSTS_FILE).resolve()
    if not known_hosts.is_file():
        logger.error("The known hosts of GitHub ({0}) are missing, so the interface submodule cannot be updated."
                     .format(known_hosts))
    # Git runs this in a shell, so every value is quoted for one. The known hosts are quoted once more, for ssh itself:
    # UserKnownHostsFile takes a list of files separated by spaces, so the path of an installation in 'Collectu GitHub'
    # would name two files that do not exist.
    os.environ['GIT_SSH_COMMAND'] = " ".join([
        "ssh",
        "-i", shlex.quote(str(token_file)),
        "-o", shlex.quote(f'UserKnownHostsFile="{known_hosts.as_posix()}"'),
        "-o", "StrictHostKeyChecking=yes",
        "-o", "IdentitiesOnly=yes",
        "-o", f"ConnectTimeout={config.GIT_SSH_CONNECT_TIMEOUT_SECONDS}",
    ])
    return True


_GITHUB_SSH = "git@github.com:"
"""How the interface submodule is addressed in .gitmodules: GitHub's ssh service on port 22."""

_GITHUB_SSH_PORT_443 = "ssh://git@ssh.github.com:443/"
"""GitHub's ssh service on port 443, for networks that block port 22. The same service with the same host keys, which
security/github_known_hosts lists for it - so falling back to it trusts nobody new."""

_port_22_blocked = False
"""Whether the interface submodule was last reached on port 443 only, so this run of the app tries that first rather
than waiting for port 22 to time out on every update."""


def _update_submodules(repo, *arguments: str):
    """
    Run `git submodule update` over ssh on port 22, and again on port 443 if that fails.

    Port 443 is reached by rewriting the url of the submodule for this one command (`url.<base>.insteadOf`), which
    git hands on to the clone and the fetch it runs inside the submodule. Nothing is written to a configuration: the
    next run of the app tries port 22 again, in case it was the network of the moment rather than the site.

    :param repo: The repository of the app.
    :param arguments: The arguments after `git submodule update`.
    :raises git.exc.GitCommandError: If the update fails on both ports.
    """
    global _port_22_blocked
    ports = [443, 22] if _port_22_blocked else [22, 443]
    for port, fallback in zip(ports, [*ports[1:], None]):
        try:
            if port == 443:
                repo.git(c=f"url.{_GITHUB_SSH_PORT_443}.insteadOf={_GITHUB_SSH}").submodule("update", *arguments)
            else:
                repo.git.submodule("update", *arguments)
            _port_22_blocked = port == 443
            return
        except git.exc.GitCommandError as e:
            if fallback is None:
                raise
            logger.warning("Could not update the interface submodule from GitHub on port {0}. Trying port {1} "
                           "instead: {2}".format(port, fallback, str(e.stderr).strip()))


def determine_version(repo=None) -> str:
    """
    Determines the version of this app and stores it in the data layer.

    Touches no network. A shallow clone carries no tags and legitimately yields a commit hash rather than a tag.

    :param repo: The repository to ask. Opened from the parent directory when not given.
    :return: The version, or "unknown" if it could not be determined.
    """
    try:
        # Asked of the repo object rather than a shell, so it resolves against the repository
        # instead of the working directory, and 'v*' cannot be glob-expanded on the way.
        repo = repo if repo is not None else _repository()
        data_layer.version = repo.git.describe(
            "--abbrev=7", "--always", "--long", "--match", "v*", "main").strip()
    except Exception as e:
        logger.warning("Could not determine the app version: {0}".format(str(e)))
    return data_layer.version


@dataclass
class _Update:
    """
    What an update would install.
    """
    commits: int = 0
    """How many commits the installation is behind it."""
    target: str | None = None
    """The id of the commit to install. None when there is nothing to install."""
    refused: list[str] = field(default_factory=list)
    """Why each release ahead of the installation that did not pass was passed over, oldest first. With a target, they
    were skipped; without one, nothing is installed because of them."""


def _signers(repo, revision: str) -> str:
    """
    The release signers file of a commit.

    Read from a commit - the installed one, or a release that passed the check - and never from the working tree, which
    a local change, or anything else that can write to the disk, could have extended.

    :param repo: The repository of the app.
    :param revision: The commit.
    :return: The content of the file, or "" if that version has none.
    """
    try:
        return repo.git.show(f"{revision}:{config.RELEASE_SIGNERS_FILE}")
    except git.exc.GitCommandError:
        return ""


def _releases_ahead(repo) -> list[str]:
    """
    The release tags whose commit the installation does not contain yet, oldest release first.

    Ahead by the history rather than by the number: a tag anybody can push onto an old commit, v99.0.0 say, names a
    commit the installation already has and so is no release ahead of it.

    :param repo: The repository of the app.
    :return: The tags, e.g. ['v2.3.1', 'v2.4.0'].
    """
    releases = []
    for tag in repo.git.tag("--list", "v*", "--no-merged", "HEAD").split():
        version = utils.signed_releases.release_version(tag)
        if version is not None:
            releases.append((version, tag))
    return [tag for _, tag in sorted(releases)]


def _verified_release(repo, tag: str, keys: list[bytes]) -> str:
    """
    Verify one release tag.

    :param repo: The repository of the app.
    :param tag: The tag.
    :param keys: The keys it may be signed with.
    :return: The id of the commit it names.
    :raises utils.signed_releases.UnverifiedRelease: If it does not pass.
    """
    # A lightweight tag is a ref to a commit and nothing that could carry a signature.
    if repo.git.cat_file("-t", f"refs/tags/{tag}") != "tag":
        raise utils.signed_releases.UnverifiedRelease(f"The tag {tag} is not signed.")
    tag_object = repo.git.cat_file("tag", f"refs/tags/{tag}", stdout_as_string=False, strip_newline_in_stdout=False)
    return utils.signed_releases.verify_tag(tag_object=tag_object, tag_name=tag, keys=keys)


def _pending_update(repo) -> _Update:
    """
    What an update would install now, from what was last fetched.

    The releases ahead of the installation are walked through oldest first, with trust carried along: each is checked
    against the signers file of the last one that passed - the installed version's, to begin with - and one that
    passes hands its own file on to the next. The newest that passes is installed.

    So a Core that missed the release which added a new key still gets there, by way of it, and nobody has to wait for
    the whole fleet before switching to that key. And a Core that passes the release revoking a key stops trusting it
    from there on, within the same update - a release signed with that key after its revocation is refused even by a
    Core that has never installed the revocation. Taking the newest release that verifies against the installed keys
    alone would install exactly that one.

    A release that fails is passed over rather than ending the walk. Otherwise one tag that anybody with push access can
    create - an unsigned v99.0.0 on a new commit - would hold every Core on its version for good: a Core keeps the tags
    it has fetched, even once they are deleted upstream.

    A Core that is level with the newest release - or past it, as one updated from the branch before releases were
    signed can be - has nothing ahead of it, and nothing to complain about.

    :param repo: The repository of the app.
    :return: What would be installed.
    """
    if not config.VERIFY_UPDATE_SIGNATURE:
        commits = sum(1 for _ in repo.iter_commits(f"{repo.active_branch}..origin/{repo.active_branch}"))
        return _Update(commits=commits, target=repo.commit(f"origin/{repo.active_branch}").hexsha if commits else None)

    keys = utils.signed_releases.trusted_keys(_signers(repo, "HEAD"))
    target, refused = None, []
    for tag in _releases_ahead(repo):
        try:
            commit = _verified_release(repo, tag, keys)
        except utils.signed_releases.UnverifiedRelease as e:
            refused.append(str(e))
            continue
        target = commit
        keys = utils.signed_releases.trusted_keys(_signers(repo, commit))
    if target is None:
        return _Update(refused=refused)
    return _Update(commits=sum(1 for _ in repo.iter_commits(f"HEAD..{target}")), target=target, refused=refused)


def _check_for_updates(with_submodule: bool = True) -> _Update:
    """
    Fetches, finds what an update would install, and clones empty submodules.

    :param with_submodule: Whether to handle submodule checks.
    :return: What an update would install.
    """
    update = _Update()
    try:
        repo = _repository()

        # A checkout without a 'main' branch should still get its update check and its submodules.
        if determine_version(repo) != "unknown":
            logger.info("The app is running on version: {0}".format(data_layer.version))

        # Update local refs. The tags with them, since a release is a tag; --force, since a tag moved upstream would
        # otherwise fail the whole fetch - and whatever it points to now has to pass the signature check anyway.
        # Without the interface, which git would fetch along: not being allowed to is no reason to miss an update.
        repo.git.fetch("origin", "--tags", "--force", "--no-recurse-submodules")

        update = _pending_update(repo)
        # Logged as errors either way: a release tag that does not hold is either a broken release or somebody
        # trying to get code onto this Core.
        for reason in update.refused:
            if update.target:
                logger.error("A newer release is skipped, because its signature does not hold: {0} The newest release "
                             "that holds is installed instead. Please report this to {1}."
                             .format(reason, config.SECURITY_EMAIL))
            else:
                logger.error("A newer release is available but is not installed, because its signature does not "
                             "hold: {0} Please report this to {1}.".format(reason, config.SECURITY_EMAIL))

        # Handle submodule. check_git_access_token() is called unconditionally because it also
        # exports GIT_SSH_COMMAND, which the submodule update in update_app depends on - it must not
        # become conditional on the interface folder happening to be empty.
        token_available = check_git_access_token()
        if token_available and with_submodule and folder_exists_and_empty("./interface"):
            logger.info("Empty interface folder detected. Trying to initialize submodule...")
            try:
                _update_submodules(repo, "--init", "--recursive")
                logger.info("Successfully cloned interface submodule. Restarting...")
                restart_application()
            except Exception as e:
                logger.error("Could not initialize interface submodule: {0}"
                             .format(str(e)), exc_info=config.EXC_INFO)
    except Exception as e:
        logger.error("Update check failed: {0}".format(str(e)), exc_info=config.EXC_INFO)
    return update


def check_for_updates(with_submodule: bool = True) -> int:
    """
    Checks for new commits and clones empty submodules.

    :param with_submodule: Whether to handle submodule checks.
    :return: Number of commits to the newest release that holds - 0 if none ahead does. A release that does not hold
        is logged as an error.
    """
    update = _check_for_updates(with_submodule=with_submodule)
    return update.commits if update.target else 0


def _number_of_stashes(repo) -> int:
    """
    How many stashes the repository of the app holds, the ones the user made by hand included.

    :param repo: The repository of the app.
    :returns: The number of stashes.
    """
    return len(repo.git.stash("list").splitlines())


def _put_back_local_changes(repo) -> str:
    """
    Apply the newest stash to the working tree. Git puts back every change which does not conflict. A file which does
    is left as the installed version has it, without conflict markers, and the stash is kept.

    :param repo: The repository of the app.
    :returns: What could not be put back, or an empty string.
    :raises git.exc.GitCommandError: If the conflicts can not be cleaned up.
    """
    try:
        repo.git.stash("pop")
        return ""
    except git.exc.GitCommandError as e:
        # Names an untracked file which the installed version has as well.
        reason = str(e.stderr).strip()
    conflicts = [name for name in repo.git.diff("--name-only", "--diff-filter=U", "-z").split("\0") if name]
    # Marks the conflicts as resolved, without changing a file.
    repo.git.reset()
    if conflicts:
        # A file the installed version does not have any more stays as the user changed it.
        tracked = repo.git(literal_pathspecs=True).ls_files("-z", "--", *conflicts).split("\0")
        tracked = [name for name in tracked if name]
        if tracked:
            repo.git(literal_pathspecs=True).checkout("HEAD", "--", *tracked)
    return ("Not every local change could be put back. They remain stashed (git stash list): {0}"
            .format(" ".join(filter(None, [", ".join(conflicts), reason]))))


def _roll_back(repo, installed: str, target: str | None, stashed: bool):
    """
    Make the working tree what it was before an update which failed. What can not be done is logged.

    :param repo: The repository of the app.
    :param installed: The id of the commit which was installed.
    :param target: The id of the commit which could not be installed, if it was tried.
    :param stashed: Whether the local changes were stashed.
    """
    try:
        repo.git.reset("--hard", installed)
        if target:
            # Git leaves the files it wrote already, if the installed version does not have them.
            added = repo.git.diff("--name-only", "--no-renames", "--diff-filter=A", "-z", installed, target)
            added = [name for name in added.split("\0") if name]
            if added:
                repo.git(literal_pathspecs=True).clean("--force", "--quiet", "--", *added)
        problem = _put_back_local_changes(repo) if stashed else ""
        if problem:
            logger.warning(problem)
        logger.info("The update failed, and the version which was installed is restored.")
    except Exception as e:
        logger.error("Could not restore the version which was installed ({0}){1}: {2}"
                     .format(installed, ". The local changes remain stashed (git stash list)" if stashed else "",
                             str(e)), exc_info=config.EXC_INFO)


def _install(repo, target: str) -> bool:
    """
    Make the working tree a commit, with all local changes stashed: tracked and untracked files, but not the ignored
    ones - the settings and the tokens stay where they are. If that fails, everything is as it was.

    :param repo: The repository of the app.
    :param target: The id of the commit.
    :returns: Whether there were local changes to stash. Otherwise, the newest stash is one the user made by hand.
    :raises git.exc.GitCommandError: If the commit can not be installed.
    """
    installed = repo.head.commit.hexsha
    # Marks conflicts left by an earlier update as resolved, without changing a file. Git stashes nothing before.
    repo.git.reset()
    stashes_before = _number_of_stashes(repo)
    try:
        repo.git.stash("push", "-u", "-m", "auto-update")
    except Exception:
        # Git fails after stashing if it can not remove a file from the working tree.
        if _number_of_stashes(repo) > stashes_before:
            _roll_back(repo, installed, target=None, stashed=True)
        raise
    stashed = _number_of_stashes(repo) > stashes_before
    try:
        # By its id rather than by the tag or the branch, which a fetch in the meantime could have moved somewhere
        # unverified.
        repo.git.reset("--hard", target)
    except Exception:
        _roll_back(repo, installed, target=target, stashed=stashed)
        raise
    return stashed


def _interface_is_outdated(repo) -> bool:
    """
    Whether the interface submodule is another version than the one the installed version of the app names.

    :param repo: The repository of the app.
    :returns: False as well if the interface was never cloned.
    """
    return any(line.startswith("+") for line in repo.git.submodule("status").splitlines())


def _update_interface(repo) -> str:
    """
    Update the interface submodule to the version the installed version of the app names, if it was cloned.

    :param repo: The repository of the app.
    :returns: Why it could not be updated, or an empty string. It is what it was before then.
    """
    if folder_exists_and_empty("./interface"):
        return ""
    reason = ""
    try:
        if check_git_access_token():
            logger.info("Updating the interface...")
            repo.git.submodule("sync", "--recursive")  # Update .git/config
            _update_submodules(repo, "--init", "--recursive", "--force")
        else:
            reason = "There is no valid git access token."
        if not _interface_is_outdated(repo):
            return ""
    except Exception as e:
        reason = str(e)
    return "The interface could not be updated and stays as it was. {0}".format(reason).strip()


def _update_outdated_interface() -> str:
    """
    Update the interface of an app which is up-to-date itself, and restart. An earlier update may not have been able
    to, since it does not hold back the app.

    :returns: What was done or could not be done, or an empty string if the interface is up-to-date.
    """
    try:
        repo = _repository()
        if not _interface_is_outdated(repo):
            return ""
    except Exception as e:
        logger.error("Could not check the version of the interface: {0}".format(str(e)), exc_info=config.EXC_INFO)
        return ""
    problem = _update_interface(repo)
    if problem:
        logger.error(problem)
        return problem
    message = "The interface was updated."
    logger.info(message)
    restart_application()
    return message


def update_app() -> str:
    """
    Installs the pending update and restarts. Local changes are put back on top of it, where they do not conflict.

    An update which can not be installed leaves the installation as it was. An interface which can not be updated does
    not hold back the app. It is updated by the next call, even if there is no update of the app by then.

    :return: Status message.
    """
    if not git:
        return "Git library is not available on the host system. Please install git to use the update functionality."

    update = _check_for_updates()

    if update.target is None:
        if update.refused:
            # The newest of them is the one an operator asked for.
            message = f"Update refused: {update.refused[-1]}"
        else:
            message = f"{config.APP_NAME} is already up-to-date."
            logger.info(message)
        return f"{message} {_update_outdated_interface()}".strip()

    try:
        logger.info("Updating app...")
        repo = _repository()
        stashed = _install(repo, update.target)
        problems = [_update_interface(repo), _put_back_local_changes(repo) if stashed else ""]

        # Refresh version info.
        check_for_updates(with_submodule=False)

        message = f"Successfully updated. {update.commits} new commit(s) applied."
        logger.info(message)
        for problem in filter(None, problems):
            logger.error(problem)
            message += f" {problem}"
        restart_application()
        return message
    except Exception as e:
        message = f"Update failed: {e}"
        logger.error(message, exc_info=config.EXC_INFO)
        return message
