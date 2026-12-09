"""Unit tests for the SPCe controller.

No hardware is required: TCP traffic goes through a fake socket that records
what is sent and replays queued replies.
"""
import errno
import socket

import pytest

import SPCe
from SPCe import (
    SpceController,
    extract_float_from_response,
    extract_int_from_response,
    extract_string_from_response,
)


# --------------------------------------------------------------------------
# Helpers and fixtures
# --------------------------------------------------------------------------

def make_response(body, bus=1):
    """Build a device reply with a valid trailing checksum.

    The checksum covers every character up to and including the space
    before it, which mirrors SpceController.validate_response.
    """
    prefix = f"{bus:02X} {body} "
    checksum = sum(ord(c) for c in prefix) % 256
    return f"{prefix}{checksum:02X}"


class FakeSocket:
    """Minimal stand-in for socket.socket."""

    def __init__(self, *_args, **_kwargs):
        self.sent = []
        self.replies = []
        self.connect_error = None
        self.recv_error = None
        self.shutdown_error = None
        self.connected_to = None
        self.closed = False
        self.blocking = True
        self.timeout = None
        self.stale = []  # data drained by _clear_socket

    def connect(self, addr):
        if self.connect_error is not None:
            raise self.connect_error
        self.connected_to = addr

    def setblocking(self, flag):
        self.blocking = flag

    def settimeout(self, value):
        self.timeout = value

    def sendall(self, data):
        self.sent.append(data)

    def recv(self, _size):
        if not self.blocking:
            if self.stale:
                return self.stale.pop(0)
            raise BlockingIOError
        if self.recv_error is not None:
            raise self.recv_error
        reply = self.replies.pop(0)
        return reply.encode("utf-8") if isinstance(reply, str) else reply

    def shutdown(self, _how):
        if self.shutdown_error is not None:
            raise self.shutdown_error

    def close(self):
        self.closed = True


@pytest.fixture(autouse=True)
def isolate_cwd(tmp_path, monkeypatch):
    """Run every test in a temp dir so any log file lands there, not the repo."""
    monkeypatch.chdir(tmp_path)


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    """Skip the inter-command delay."""
    monkeypatch.setattr(SPCe.time, "sleep", lambda _s: None)


@pytest.fixture
def fake_socket(monkeypatch):
    """Patch socket creation in SPCe and return the fake instance."""
    sock = FakeSocket()
    monkeypatch.setattr(SPCe.socket, "socket", lambda *a, **k: sock)
    return sock


@pytest.fixture
def ctrl():
    """Unconnected controller without a logger."""
    return SpceController(log=False)


@pytest.fixture
def connected(ctrl, fake_socket):
    """Controller connected over the fake socket."""
    ctrl.connect("127.0.0.1", 10001)
    assert ctrl.is_connected()
    fake_socket.sent.clear()
    return ctrl, fake_socket


@pytest.fixture
def sim():
    """Connected controller in simulate mode."""
    c = SpceController(simulate=True, log=False)
    c.connect("127.0.0.1", 10001)
    return c


# --------------------------------------------------------------------------
# Initialization
# --------------------------------------------------------------------------

def test_initialization():
    """Test initialization."""
    controller = SpceController()
    assert not controller.connected


def test_initialization_defaults(ctrl):
    assert ctrl.bus_address == 1
    assert ctrl.simulate is False
    assert ctrl.sock is None
    assert not ctrl.is_connected()


@pytest.mark.parametrize("bus", [0, 256, -1])
def test_initialization_bus_out_of_range(bus):
    with pytest.raises(ValueError):
        SpceController(bus_address=bus, log=False)


def test_initialization_custom_bus_and_simulate():
    c = SpceController(bus_address=5, simulate=True, log=False)
    assert c.bus_address == 5
    assert c.simulate is True
    assert c.status_string == "Simulate mode enabled."


# --------------------------------------------------------------------------
# Connection handling
# --------------------------------------------------------------------------

def test_connection_fail():
    """Test connection failure over a real socket.

    Port 1 is privileged, so no test process can be listening on it, and it
    is below every ephemeral range, so the client cannot connect to itself.
    A high port such as 50000 is in Linux's ephemeral range (32768-60999),
    where either can happen and the connect then succeeds.
    """
    controller = SpceController()
    try:
        controller.connect(host="127.0.0.1", port=1)
        assert not controller.connected
    finally:
        controller.sock.close()


def test_connect_success(ctrl, fake_socket):
    ctrl.connect("192.168.1.10", 10001)
    assert ctrl.is_connected()
    assert ctrl.sock is fake_socket
    assert fake_socket.connected_to == ("192.168.1.10", 10001)
    # _clear_socket leaves the socket blocking with a timeout
    assert fake_socket.blocking is True
    assert fake_socket.timeout == 2.0


def test_connect_drains_stale_data(ctrl, fake_socket):
    fake_socket.stale = [b"junk1", b"junk2"]
    ctrl.connect("127.0.0.1", 10001)
    assert fake_socket.stale == []
    assert ctrl.is_connected()


def test_connect_refused(ctrl, fake_socket):
    fake_socket.connect_error = OSError(errno.ECONNREFUSED, "Connection refused")
    ctrl.connect("127.0.0.1", 10001)
    assert not ctrl.is_connected()
    assert "Connection refused" in ctrl.status_string


def test_connect_already_connected(ctrl, fake_socket):
    fake_socket.connect_error = OSError(errno.EISCONN, "Already connected")
    ctrl.connect("127.0.0.1", 10001)
    assert ctrl.is_connected()


def test_connect_reuses_existing_socket(ctrl, fake_socket):
    existing = FakeSocket()
    ctrl.sock = existing
    ctrl.connect("127.0.0.1", 10001)
    assert ctrl.sock is existing
    assert existing.connected_to == ("127.0.0.1", 10001)


@pytest.mark.parametrize("con_type", ["serial", "bogus"])
def test_connect_unsupported_con_type(ctrl, fake_socket, con_type):
    ctrl.connect("127.0.0.1", 10001, con_type=con_type)
    assert not ctrl.is_connected()
    assert ctrl.sock is None


@pytest.mark.parametrize("host, port", [
    (12345, 10001),          # host not a string
    ("127.0.0.1", "10001"),  # port not an int
])
def test_connect_invalid_params(host, port):
    # validate_connection_params logs through self.logger, so use one here
    c = SpceController(logfile=f"spce_test_{host}_{port}")
    c.connect(host, port)
    assert not c.is_connected()
    assert c.status_string.startswith("Invalid connection args")


def test_connect_simulate_does_not_open_socket(fake_socket, sim):
    assert sim.is_connected()
    assert sim.sock is None
    assert fake_socket.connected_to is None


def test_disconnect(connected):
    ctrl, sock = connected
    ctrl.disconnect()
    assert not ctrl.is_connected()
    assert ctrl.sock is None
    assert sock.closed


def test_disconnect_error_still_disconnects(connected):
    ctrl, sock = connected
    sock.shutdown_error = OSError(errno.ENOTCONN, "Not connected")
    ctrl.disconnect()
    assert not ctrl.is_connected()
    assert ctrl.sock is None
    assert "Disconnection error" in ctrl.status_string


def test_disconnect_when_not_connected(ctrl):
    ctrl.disconnect()
    assert not ctrl.is_connected()
    assert ctrl.status_string == "Already disconnected."


def test_disconnect_simulate(sim):
    sim.disconnect()
    assert not sim.is_connected()


# --------------------------------------------------------------------------
# Command formatting
# --------------------------------------------------------------------------

@pytest.mark.parametrize("bus, code, data, expected", [
    (1, 0x0B, None, "~ 01 0B 33\r"),
    (1, 0x12, "0050", "~ 01 12 0050 09\r"),
    (0x1F, 0x01, None, "~ 1F 01 38\r"),
])
def test_create_command_known_values(ctrl, bus, code, data, expected):
    ctrl.bus_address = bus
    assert ctrl.create_command(code, data) == expected


@pytest.mark.parametrize("data", [None, "", "YES", "0050", "1.25"])
def test_create_command_structure(ctrl, data):
    cmd = ctrl.create_command(0x0E, data)
    assert cmd.startswith("~ 01 0E ")
    assert cmd.endswith("\r")
    body, checksum = cmd[1:-1].rsplit(" ", 1)
    body += " "
    assert int(checksum, 16) == sum(ord(c) for c in body) % 256
    if data:
        assert f" {data} " in cmd
    else:
        assert cmd.count(" ") == 3


# --------------------------------------------------------------------------
# Response validation
# --------------------------------------------------------------------------

def test_validate_response_ok(ctrl):
    assert ctrl.validate_response(make_response("OK 00 1.2E-09 TORR"))


def test_validate_response_other_bus():
    c = SpceController(bus_address=5, log=False)
    assert c.validate_response(make_response("OK 00 SPCe", bus=5))
    assert not c.validate_response(make_response("OK 00 SPCe", bus=1))
    assert c.status_string == "Invalid bus address from device."


def test_validate_response_bad_checksum(ctrl):
    good = make_response("OK 00 1.2E-09 TORR")
    bad = good[:-2] + ("00" if not good.endswith("00") else "01")
    assert not ctrl.validate_response(bad)
    assert ctrl.status_string == "Invalid checksum from device."


def test_validate_response_unreadable_checksum(ctrl):
    assert not ctrl.validate_response("01 OK 00 1.2E-09 TORR ZZ")
    assert ctrl.status_string == "Unable to read checksum from device."


@pytest.mark.parametrize("bus", [1, 9, 10, 15, 16, 0x7F, 0xAB, 255])
def test_validate_response_full_bus_range(bus):
    c = SpceController(bus_address=bus, log=False)
    assert c.validate_response(make_response("OK 00 SPCe", bus=bus))
    # same reply from a different address is rejected
    other = bus + 1 if bus < 255 else 1
    assert not c.validate_response(make_response("OK 00 SPCe", bus=other))


@pytest.mark.parametrize("response", ["", "   ", "XX OK 00 FOO 12"])
def test_validate_response_garbage(ctrl, response):
    assert not ctrl.validate_response(response)
    assert ctrl.status_string == "Invalid response from device."


def test_validate_response_error_reply(ctrl):
    assert not ctrl.validate_response(make_response("ER 04 BAD COMMAND"))
    assert "BAD COMMAND" in ctrl.status_string


# --------------------------------------------------------------------------
# Response parsing helpers
# --------------------------------------------------------------------------

@pytest.mark.parametrize("response, expected", [
    ("01 OK 00 1.2E-09 TORR 4A", 1.2e-09),
    ("01 OK 00 3.5e+02 MBAR 11", 350.0),
    ("01 OK 00 -4.25 V 11", -4.25),
    ("01 OK 00 7000 V 11", 7000.0),
])
def test_extract_float(response, expected):
    assert extract_float_from_response(response) == pytest.approx(expected)


def test_extract_float_no_number():
    assert extract_float_from_response("01 OK 00 ABC 11") is None


@pytest.mark.parametrize("response, expected", [
    ("01 OK 00 0050 3C", 50),
    ("01 OK 00 3 3C", 3),
    ("01 OK 00 -12 3C", -12),
    ("01 OK 00 NONE 3C", None),
])
def test_extract_int(response, expected):
    assert extract_int_from_response(response) == expected


@pytest.mark.parametrize("response, expected", [
    ("01 OK 00 SPCe 3C", "SPCe"),
    ("01 OK 00 RUNNING 3C", "RUNNING"),
    ("01 OK 00 FIRMWARE VERSION 1.23 3C", "FIRMWARE VERSION 1.23"),
    ("01 OK 00 ARC=YES 3C", "YES"),
    ("01 OK 00 MODE=1,UNITS=T 3C", "1"),
    ("01 OK 00 3C", ""),
])
def test_extract_string(response, expected):
    assert extract_string_from_response(response) == expected


# --------------------------------------------------------------------------
# Low-level send / receive
# --------------------------------------------------------------------------

def test_send_command_not_connected(ctrl):
    assert ctrl._send_command("~ 01 07 37\r") is False  # pylint: disable=W0212


def test_send_command(connected):
    ctrl, sock = connected
    assert ctrl._send_command("~ 01 07 37\r") is True  # pylint: disable=W0212
    assert sock.sent == [b"~ 01 07 37\r"]


def test_send_command_simulate(sim, capsys):
    assert sim._send_command("CMD") is True  # pylint: disable=W0212
    assert "[SIM SEND] CMD" in capsys.readouterr().out


def test_read_reply(connected):
    ctrl, sock = connected
    sock.replies.append(" 01 OK 00 SPCe 3C \r\n")
    assert ctrl._read_reply() == "01 OK 00 SPCe 3C"  # pylint: disable=W0212


def test_read_reply_not_connected(ctrl):
    assert ctrl._read_reply() is None  # pylint: disable=W0212


def test_read_reply_error_raises_ioerror(connected):
    ctrl, sock = connected
    sock.recv_error = ConnectionResetError("reset")
    with pytest.raises(IOError, match="reset"):
        ctrl._read_reply()  # pylint: disable=W0212


def test_send_request_not_connected(ctrl):
    assert ctrl._send_request("CMD") == "NOT CONNECTED"  # pylint: disable=W0212


def test_send_request_simulate(sim, capsys):
    assert sim._send_request("CMD") == "SIM_RESPONSE"  # pylint: disable=W0212
    assert "[SIM REQ] CMD" in capsys.readouterr().out


def test_send_request_timeout(connected):
    ctrl, sock = connected
    sock.recv_error = socket.timeout()
    assert ctrl._send_request("CMD") == "TIMEOUT"  # pylint: disable=W0212


def test_send_request_invalid_reply(connected):
    ctrl, sock = connected
    sock.replies.append("01 OK 00 SPCe 00")  # wrong checksum
    assert ctrl._send_request("CMD") == "NOT VALID"  # pylint: disable=W0212


def test_send_request_error_reply(connected):
    ctrl, sock = connected
    sock.replies.append(make_response("ER 04 BAD COMMAND"))
    assert ctrl._send_request("CMD") == "NOT VALID"  # pylint: disable=W0212


@pytest.mark.parametrize("rtype, body, expected", [
    ("S", "OK 00 SPCe", "SPCe"),
    ("s", "OK 00 SPCe", "SPCe"),
    ("F", "OK 00 5.0E-08 TORR", 5.0e-08),
    ("f", "OK 00 5.0E-08 TORR", 5.0e-08),
    ("I", "OK 00 0050", 50),
    ("i", "OK 00 0050", 50),
])
def test_send_request_response_types(connected, rtype, body, expected):
    ctrl, sock = connected
    sock.replies.append(make_response(body) + "\r")
    result = ctrl._send_request("CMD", rtype)  # pylint: disable=W0212
    assert result == expected
    assert type(result) is type(expected)  # pylint: disable=C0123


# --------------------------------------------------------------------------
# High-level commands: what goes on the wire and what comes back
# --------------------------------------------------------------------------

# (method name, args, command code, data field, reply body, expected result)
COMMAND_CASES = [
    ("read_model", (), 0x01, None, "OK 00 SPCe", "SPCe"),
    ("read_version", (), 0x02, None, "OK 00 FV 1.23", "FV 1.23"),
    ("set_arc_detect", (True,), 0x91, "YES", "OK 00", ""),
    ("set_arc_detect", (False,), 0x91, "NO", "OK 00", ""),
    ("get_arc_detect", (), 0x92, None, "OK 00 YES", "YES"),
    ("read_current", (), 0x0A, None, "OK 00 1.5E-06 AMPS", 1.5e-06),
    ("read_pressure", (), 0x0B, None, "OK 00 2.3E-09 TORR", 2.3e-09),
    ("read_voltage", (), 0x0C, None, "OK 00 5600", 5600.0),
    ("set_units", ("T",), 0x0E, "T", "OK 00", ""),
    ("set_units", ("m",), 0x0E, "M", "OK 00", ""),
    ("set_units", ("p",), 0x0E, "P", "OK 00", ""),
    ("get_pump_status", (), 0x0D, None, "OK 00 RUNNING", "RUNNING"),
    ("get_pump_size", (), 0x11, None, "OK 00 0050 L/S", 50),
    ("set_pump_size", (50,), 0x12, "0050", "OK 00", ""),
    ("set_pump_size", (0,), 0x12, "0000", "OK 00", ""),
    ("set_pump_size", (9999,), 0x12, "9999", "OK 00", ""),
    ("get_cal_factor", (), 0x1D, None, "OK 00 1.00", 1.0),
    ("set_cal_factor", (1.0,), 0x1E, "1.00", "OK 00", ""),
    ("set_cal_factor", (0.0,), 0x1E, "0.00", "OK 00", ""),
    ("set_cal_factor", (9.99,), 0x1E, "9.99", "OK 00", ""),
    ("set_auto_restart", (True,), 0x33, "YES", "OK 00", ""),
    ("set_auto_restart", (False,), 0x33, "NO", "OK 00", ""),
    ("get_auto_restart", (), 0x34, None, "OK 00 YES", "YES"),
    ("start_pump", (), 0x37, None, "OK 00", ""),
    ("stop_pump", (), 0x38, None, "OK 00", ""),
    ("lock_keypad", (True,), 0x44, None, "OK 00", ""),
    ("lock_keypad", (False,), 0x45, None, "OK 00", ""),
    ("get_analog_mode", (), 0x50, None, "OK 00 3", 3),
    ("set_analog_mode", (0,), 0x51, "0", "OK 00", ""),
    ("set_analog_mode", (10,), 0x51, "10", "OK 00", ""),
    ("high_voltage_on", (), 0x61, None, "OK 00 YES", "YES"),
    ("set_hv_autorecovery", (2,), 0x68, "2", "OK 00", ""),
    ("get_hv_autorecovery", (), 0x69, None, "OK 00 1", "1"),
    ("set_comm_mode", (1,), 0xD3, "1", "OK 00", ""),
    ("get_comm_mode", (), 0xD4, None, "OK 00 1", 1),
    ("set_comm_interface", (0,), 0x4B, "0", "OK 00", ""),
    ("set_comm_interface", (5,), 0x4B, "5", "OK 00", ""),
]


@pytest.mark.parametrize("method, args, code, data, body, expected", COMMAND_CASES)
def test_command_round_trip(connected, method, args, code, data, body, expected):
    ctrl, sock = connected
    sock.replies.append(make_response(body) + "\r")
    result = getattr(ctrl, method)(*args)
    assert sock.sent == [ctrl.create_command(code, data).encode("utf-8")]
    if isinstance(expected, float):
        assert result == pytest.approx(expected)
    else:
        assert result == expected


def test_reset_sends_without_reading(connected):
    ctrl, sock = connected
    assert ctrl.reset() is True
    assert sock.sent == [ctrl.create_command(0x07).encode("utf-8")]
    assert sock.replies == []


@pytest.mark.parametrize("bus, hex_addr", [
    (1, b"01"), (5, b"05"), (10, b"0A"), (16, b"10"), (0xAB, b"AB"), (255, b"FF"),
])
def test_commands_use_bus_address(fake_socket, bus, hex_addr):
    c = SpceController(bus_address=bus, log=False)
    c.connect("127.0.0.1", 10001)
    fake_socket.replies.append(make_response("OK 00 2.3E-09 TORR", bus=bus))
    assert c.read_pressure() == pytest.approx(2.3e-09)
    assert fake_socket.sent[-1].startswith(b"~ " + hex_addr + b" 0B ")


@pytest.mark.parametrize("method", [
    "read_model", "read_pressure", "get_pump_size", "start_pump", "stop_pump",
])
def test_commands_not_connected(ctrl, method):
    assert getattr(ctrl, method)() == "NOT CONNECTED"


@pytest.mark.parametrize("method", ["read_pressure", "get_pump_status", "read_model"])
def test_commands_simulate(sim, method):
    assert getattr(sim, method)() == "SIM_RESPONSE"


# --------------------------------------------------------------------------
# Argument validation (must raise before anything is sent)
# --------------------------------------------------------------------------

@pytest.mark.parametrize("method, arg", [
    ("set_units", "X"),
    ("set_units", "torr"),
    ("set_pump_size", -1),
    ("set_pump_size", 10000),
    ("set_cal_factor", -0.01),
    ("set_cal_factor", 10.0),
    ("set_analog_mode", -1),
    ("set_analog_mode", 7),
    ("set_analog_mode", 11),
    ("set_hv_autorecovery", 3),
    ("set_hv_autorecovery", -1),
    ("set_comm_mode", 3),
    ("set_comm_interface", 6),
    ("set_comm_interface", -1),
])
def test_setter_validation(connected, method, arg):
    ctrl, sock = connected
    with pytest.raises(ValueError):
        getattr(ctrl, method)(arg)
    assert sock.sent == []


# --------------------------------------------------------------------------
# get_atomic_value
# --------------------------------------------------------------------------

@pytest.mark.parametrize("item, code, body, expected", [
    ("pressure", 0x0B, "OK 00 2.3E-09 TORR", 2.3e-09),
    ("current", 0x0A, "OK 00 1.5E-06 AMPS", 1.5e-06),
    ("voltage", 0x0C, "OK 00 5600", 5600.0),
])
def test_get_atomic_value(connected, item, code, body, expected):
    ctrl, sock = connected
    sock.replies.append(make_response(body))
    assert ctrl.get_atomic_value(item) == pytest.approx(expected)
    assert sock.sent == [ctrl.create_command(code).encode("utf-8")]


@pytest.mark.parametrize("item", ["", "temperature", "Pressure"])
def test_get_atomic_value_invalid(connected, item):
    ctrl, sock = connected
    assert ctrl.get_atomic_value(item) is None
    assert sock.sent == []
    assert "Invalid item" in ctrl.status_string
