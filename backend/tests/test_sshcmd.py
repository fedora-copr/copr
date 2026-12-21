"""
Test the SSHConnection class
"""

from unittest import mock

from copr_backend.sshcmd import SSHConnection


def test_ipv4_ipv6_rsync():
    connection = SSHConnection(
        "test", "2620:52:3:1:dead:beef:cafe:c149", config_file="something",
    )
    # pylint: disable=protected-access
    assert connection._full_source_path("/xyz") == "test@[2620:52:3:1:dead:beef:cafe:c149]:/xyz"
    connection = SSHConnection(
        "test", "192.168.0.1", config_file="something",
    )
    assert connection._full_source_path("/xyz") == "test@192.168.0.1:/xyz"


def test_rsync_download_no_shell(tmp_path):
    """
    The rsync download command must be run without a shell, so that
    attacker-controlled values (host, paths, rsync filters, ...) can not
    lead to a local command injection.
    """
    dest = str(tmp_path)
    connection = SSHConnection(
        "user; evil",
        "host`evil`",
        config_file="/evil path/config",
    )
    proc = mock.MagicMock()
    proc.returncode = 0
    popen = mock.MagicMock()
    popen.return_value.__enter__.return_value = proc

    with mock.patch("copr_backend.sshcmd.subprocess.Popen", popen):
        # pylint: disable=protected-access
        connection._rsync_download(
            "/src", dest, "log file; name", None,
            ["+ success", "- *; rm -rf /"],
        )

    assert popen.call_count == 1
    args, kwargs = popen.call_args
    assert not kwargs.get("shell")
    assert isinstance(args[0], list)
    command = args[0]
    assert command[0] == "/usr/bin/rsync"
    # Neither the metacharacter-containing values nor the output
    # redirection may be shell-interpreted anywhere in the command.
    assert "&>" not in command
    # Everything that rsync gets as a single argument must be a single
    # list item -- nothing is concatenated and later shell-parsed.
    assert "user; evil@host`evil`:/src" in command
    assert "ssh -F '/evil path/config'" in command
    assert dest + "/" in command
    assert command.count("--filter") == 2
    assert "+ success" in command
    assert "- *; rm -rf /" in command
    # The log file is opened by us, not by a shell redirect.
    assert (tmp_path / "log file; name").exists()
