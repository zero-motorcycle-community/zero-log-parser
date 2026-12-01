"""Tests for EVENT_LOG_LEVEL_RULES: levels set by what an event means, applied
before the keyword match in determine_log_level(). One case per rule, the
soft reset split both ways, and events the rules leave alone. Text entries
(type 0xFD) go through a synthetic legacy file end to end; counts, times,
bank and module numbers are invented."""

import json
import os
import struct
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from zero_log_parser import (EVENT_LOG_LEVEL_RULES, LogData, LogFile,
                             determine_log_level, event_log_level)

T1 = 1_700_000_000


def _write_minimal_rev0_file(path, entries_bytes):
    """A minimal REV0 MBB file: magic, an a1a1a1a1 fencepost, and an
    a2a2a2a2 event-log header pointing at the given framed entry bytes."""
    header = bytearray(0x600)
    header[0:4] = b'MBB\x00'
    header[0x26:0x2a] = b'\xa1\xa1\xa1\xa1'
    header[0x2a:0x2a + 20] = b'Jan  1 2020 00:00:00'
    entries_start = 0x610
    entries_end = entries_start + len(entries_bytes)
    header += b'\xa2\xa2\xa2\xa2'
    header += struct.pack('<III', entries_end, entries_start, len(entries_bytes))
    header += b'\x00' * (entries_start - len(header))
    with open(path, 'wb') as f:
        f.write(bytes(header) + bytes(entries_bytes))


def _entry(message_type, timestamp, payload):
    body = bytes([message_type]) + struct.pack('<I', timestamp) + bytes(payload)
    # no escaping here, so the test values must not contain 0xb2 or 0xfe
    assert b'\xb2' not in body and b'\xfe' not in body, hex(timestamp)
    return bytearray([0xb2, len(body) + 2]) + bytearray(body)


def _entries(entries_bytes):
    """JSON entries as emitted."""
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, 'test.bin')
        _write_minimal_rev0_file(path, entries_bytes)
        ld = LogData(LogFile(path), timezone_offset=0)
        out = os.path.join(d, 'test.json')
        ld.emit_json_decoding(out)
        with open(out) as f:
            return json.load(f)['entries']

CASES = {
    'can-bus-error': ('CAN2 STUFF error. count=37', 'WARNING'),
    'cib-routine': ('CIB timeout: 4321 ms', 'INFO'),
    'charger-fault-cleared': ('CHARGER 3: Overtemp fault cleared', 'INFO'),
    'read-failed-reset-defaults': ('Odometer Read Failed, Resetting to 12345 km', 'WARNING'),
    'sevcon-restart': ('Restarting Sevcon to clear cutout fault', 'WARNING'),
    'retrying': ('Precharge timeout on mod 7, retrying', 'WARNING'),
    'default-word': ('Making bank 2 default boot bank on BMS 5...', 'INFO'),
    'errors-cleared': ('Enabled bms 4 clear faults flag', 'INFO'),
    'watchdog-setup': ('Setting watchdog timeout to 17 seconds to allow bootloader time to start...', 'INFO'),
    'set-and-cleared': ('Fault set & cleared since last time faults logged: HIGH_THROTTLE', 'WARNING'),
    'non-critical-contactor': ('Sending non critical contactor open command to PackIO. TSIPS: 987ms', 'WARNING'),
    'bluetooth': ('RN-42 autoconnect sequence failed after 9  retries', 'WARNING'),
    'dash-comms': ('Failed to send nav pkt to dash. ISOTP_RET=6', 'WARNING'),
    'soft-reset-crash': ('CPU Soft Reset:            Hard Fault', 'WARNING'),
    'soft-reset-other': ('CPU Soft Reset:            Key cycle from charge fault shutdown', 'WARNING'),
    'abs-sila': ('ABS SILA reporting an error', 'WARNING'),
    'low-chassis-isolation': ('Low Chassis Isolation', 'WARNING'),
}

UNCHANGED = (
    'Chassis Isolation Fault',
    'CHARGER 3: Overtemp fault set',
    'SelfTest Failed. Flags: 0x0042',
    'Entering Critical Error Shutdown',
    'WDT Timeout.',
)


def _levels(texts):
    buf = bytearray()
    for i, text in enumerate(texts):
        buf += _entry(0xFD, T1 + i, text.encode('latin1') + b'\x00')
    return {e['event']: e['log_level'] for e in _entries(buf)}


def test_every_rule_has_a_case():
    assert {rule for rule, _, _ in EVENT_LOG_LEVEL_RULES} == set(CASES)


def test_each_rule_sets_its_level_end_to_end():
    got = _levels([text for text, _ in CASES.values()])
    for rule, (text, level) in CASES.items():
        assert got[text] == level, rule
        assert event_log_level(text) == level, rule


def test_soft_reset_split_both_ways():
    # The firmware pads the reason with a run of spaces; a leading space also occurs.
    crash = ['CPU Soft Reset:            Hard Fault', ' CPU Soft Reset:            Hard Fault']
    other = ['CPU Soft Reset:            Key cycle from charge fault shutdown',
             'CPU Soft Reset:            Key cycle from critical error shutdown.',
             'CPU Soft Reset: Failed to Hibernate',
             'CPU Soft Reset: Hibernate Aborted']
    got = _levels(crash + other)
    assert [got[t] for t in crash] == ['WARNING'] * 2
    assert [got[t] for t in other] == ['WARNING'] * 4
    # the crash itself stays an error
    assert event_log_level('Hard Fault Exception Occured.') == 'ERROR'
    assert event_log_level('Hard Fault Interrupt Occured.  Stack:') == 'ERROR'


def test_rn42_retry_text_is_warning():
    assert event_log_level('Turn off command mode on RN-42 failed after 3 retries, toggling reset pin') == 'WARNING'
    assert event_log_level('RN-42 configuration FAILED') == 'WARNING'


def test_keep_events_stay_error():
    got = _levels(UNCHANGED)
    for text in UNCHANGED:
        assert got[text] == 'ERROR' == determine_log_level(text), text


def test_rules_do_not_widen_to_neighbouring_text():
    """Text that shares words with a rule but is not one of its events falls
    through to the keyword match."""
    for text in ('CAN2 bus off error', 'CHARGER 3: Overtemp fault set',
                 'CPU Soft Reset: Brownout fault', 'Settings Read Failed',
                 'Accelerometer Selftest Failed'):
        assert event_log_level(text) == determine_log_level(text) == 'ERROR', text


def test_low_chassis_isolation_is_a_warning():
    # a 0x3A entry: uint32 resistance in kOhms, uint8 cell number
    entry, = _entries(_entry(0x3A, T1, struct.pack('<IB', 42, 7)))
    assert entry['event'] == 'Low Chassis Isolation'
    assert entry['structured_data']['resistance_kohms'] == 42
    assert entry['structured_data']['affected_cell_number'] == 7
    assert entry['log_level'] == 'WARNING'
    assert event_log_level('Low Chassis Isolation') == 'WARNING'
    # neighbouring text keeps the keyword level
    assert event_log_level('MBB BMS Isolation Fault') == determine_log_level('MBB BMS Isolation Fault') == 'ERROR'
