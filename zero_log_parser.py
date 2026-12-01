#!/usr/bin/env python3

"""
Little decoder utility to parse Zero Motorcycle main bike board (MBB) and
battery management system (BMS) logs. These may be extracted from the bike
using the Zero mobile app. Once paired over bluetooth, select 'Support' >
'Email bike logs' and send the logs to yourself rather than / in addition to
zero support.

Usage:

   $ python zero_log_parser.py <*.bin file> [-o output_file]

Architecture:
This parser uses a hybrid approach combining Gen2/Gen3 binary parsing with
structured data extraction. Gen2 parsers have been optimized to generate
structured data directly from binary data, eliminating the "string formatting
→ regex re-parsing" overhead that existed previously.

Gen2 Parser Optimization - Completed (19 methods):
- Phase 1: disarmed_status(), bms_contactor_state(), bms_soc_adj_voltage()
- Phase 2: battery_status(), bms_discharge_cut(), bms_contactor_drive()
- Phase 3: bms_curr_sens_zero(), sevcon_status(), bms_isolation_fault(), power_state()
- Phase 4: charger_status(), bms_reflash(), key_state()
- Phase 5: battery_discharge_current_limited(), low_chassis_isolation(), sevcon_power_state(), battery_contactor_closed()
- Additional: vehicle_state_telemetry(), sensor_data()

All optimized parsers use direct binary extraction via BinaryTools.unpack() and
generate structured JSON data with human-readable conditions for all output formats.
This eliminates the previous "string formatting → regex re-parsing" overhead while
maintaining full backward compatibility. Redundant patterns removed from improve_message_parsing.

"""

import codecs
import json
import logging
import os
import re
import string
import struct
from collections import OrderedDict, namedtuple
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from math import trunc
from time import gmtime, localtime, strftime
from typing import Dict, List, Union, Optional

# Parser version - try to import from package, fallback to hardcoded
try:
    from src.zero_log_parser import __version__ as PARSER_VERSION
except ImportError:
    PARSER_VERSION = "2.2.0"  # Fallback version

# Localized time format - use system locale preference
ZERO_TIME_FORMAT = '%Y-%m-%d %H:%M:%S'  # ISO format is more universal
# The output from the MBB (via serial port) lists time as GMT-7
MBB_TIMESTAMP_GMT_OFFSET = -7 * 60 * 60


class UnescapeError(ValueError):
    """Raised by BinaryTools.unescape_block for a 0xfe 0x00 pair, which has no
    decoded value under the escape rule (0xfe xor (next - 1)). Real logs carry
    this pair only in damaged entries; the valid escape pairs are fe 01 (0xfe)
    and fe 4d (0xb2)."""


class MismatchingVinError(Exception):
    """Raised when attempting to merge LogData objects with different VINs"""
    def __init__(self, vin1, vin2):
        self.vin1 = vin1
        self.vin2 = vin2
        super().__init__(f"Cannot merge logs with different VINs: '{vin1}' != '{vin2}'")


try:
    from src.zero_log_parser.utils import get_timezone_offset
except ImportError:
    try:
        from zero_log_parser.utils import get_timezone_offset
    except ImportError:
        pass


@dataclass
class ProcessedLogEntry:
    """Standardized log entry structure for all output formats"""
    entry_number: int
    timestamp: str
    sort_timestamp: float
    log_level: str
    event: str
    conditions: str
    uninterpreted: str = ""
    structured_data: Optional[dict] = None
    has_structured_data: bool = False
    message_type: str = "unknown"
    original_timestamp: Optional[str] = None  # Raw timestamp before interpolation

    def __eq__(self, other):
        """
        Compare ProcessedLogEntry objects based on content, not sequence.

        Compares: original_timestamp (or timestamp), event, message_type,
        and structured_data if available, otherwise conditions.
        Excludes: entry_number, log_level, sort_timestamp, uninterpreted, has_structured_data
        """
        if not isinstance(other, ProcessedLogEntry):
            return False

        # Use original_timestamp if available, fallback to timestamp
        self_ts = self.original_timestamp or self.timestamp
        other_ts = other.original_timestamp or other.timestamp

        # Use structured_data if available, otherwise use conditions
        self_content = self.structured_data if self.structured_data else self.conditions
        other_content = other.structured_data if other.structured_data else other.conditions

        return (
            self_ts == other_ts and
            self.event == other.event and
            self.message_type == other.message_type and
            self_content == other_content
        )

    def __hash__(self):
        """
        Generate hash based on content for set operations and deduplication.

        Uses same fields as __eq__: original_timestamp (or timestamp), event,
        message_type, and structured_data or conditions.
        """
        # Use original_timestamp if available, fallback to timestamp
        timestamp_val = self.original_timestamp or self.timestamp

        # Handle structured_data vs conditions with robust hashing for complex data
        if self.structured_data:
            # Convert to JSON string for consistent hashing of complex data structures
            import json
            content_val = json.dumps(self.structured_data, sort_keys=True, separators=(',', ':'))
        else:
            content_val = self.conditions

        return hash((
            timestamp_val,
            self.event,
            self.message_type,
            content_val
        ))


def improve_message_parsing(event_text: str, conditions_text: str = None, verbosity_level: int = 1, logger=None) -> tuple:
    """
    Improve message parsing by removing redundant prefixes and converting structured data to JSON.

    Args:
        event_text: The event text to process
        conditions_text: Optional conditions text
        verbosity_level: Verbosity level (0=quiet, 1=normal, 2=verbose, 3+=very verbose)
        logger: Logger instance for verbose output

    Returns tuple: (improved_event, improved_conditions, json_data, has_json_data, was_modified, modification_type)

    Note: This method tracks modifications to help identify which Gen2 binary parsers
    need to incorporate advanced message parsing directly for optimization.
    """
    if not event_text:
        return event_text, conditions_text, None, False, False, None

    improved_event = event_text
    improved_conditions = conditions_text
    json_data = None
    was_modified = False
    modification_type = None

    # Remove redundant DEBUG: prefix since we have log_level
    original_event = improved_event
    if improved_event.startswith('DEBUG: '):
        improved_event = improved_event[7:]
        was_modified = True
        modification_type = "prefix_removal"
    elif improved_event.startswith('INFO: '):
        improved_event = improved_event[6:]
        was_modified = True
        modification_type = "prefix_removal"
    elif improved_event.startswith('ERROR: '):
        improved_event = improved_event[7:]
        was_modified = True
        modification_type = "prefix_removal"
    elif improved_event.startswith('WARNING: '):
        improved_event = improved_event[9:]
        was_modified = True
        modification_type = "prefix_removal"

    # Handle edge cases only - most patterns have been moved to optimized Gen2 parsers
    try:
        # Handle abbreviated hex patterns from newer log formats (2025+)
        if re.match(r'^0x[0-9a-f]+(\s+0x[0-9a-f]+)*$', improved_event or '', re.IGNORECASE):
            # Parse hex pattern like "0x28 0x02" or "0x01"
            hex_parts = improved_event.split()
            if len(hex_parts) >= 1:
                try:
                    main_type = int(hex_parts[0], 16)
                    # Handle specific abbreviated patterns for newer formats
                    if main_type == 0x28:  # Battery CAN Link Up
                        if len(hex_parts) >= 2:
                            module_num = int(hex_parts[1], 16)
                            improved_event = f"Module {module_num:02d} CAN Link Up"
                        else:
                            improved_event = "Battery CAN Link Up"
                        improved_conditions = None
                        was_modified = True
                        modification_type = "hex_pattern_expansion"
                        if verbosity_level >= 2 and logger:
                            logger.debug(f"Hex pattern expanded: {original_event} → {improved_event} (needs Gen2 optimization)")
                    elif main_type == 0x29:  # Battery CAN Link Down
                        if len(hex_parts) >= 2:
                            module_num = int(hex_parts[1], 16)
                            improved_event = f"Module {module_num:02d} CAN Link Down"
                        else:
                            improved_event = "Battery CAN Link Down"
                        improved_conditions = None
                        was_modified = True
                        modification_type = "hex_pattern_expansion"
                        if verbosity_level >= 2 and logger:
                            logger.debug(f"Hex pattern expanded: {original_event} → {improved_event} (needs Gen2 optimization)")
                    else:
                        # Mark other unknown hex patterns
                        improved_event = f"Unknown (Type 0x{main_type:02x})"
                        if len(hex_parts) > 1:
                            data_parts = [f"0x{int(part, 16):02x}" for part in hex_parts[1:]]
                            improved_conditions = f"Data: {' '.join(data_parts)}"
                        else:
                            improved_conditions = "No additional data"
                        was_modified = True
                        modification_type = "hex_pattern_expansion"
                        if verbosity_level >= 2 and logger:
                            logger.debug(f"Hex pattern expanded: {original_event} → {improved_event} (needs Gen2 optimization)")
                except ValueError:
                    # If hex conversion fails, mark as malformed
                    improved_event = f"Unknown - {improved_event}"
                    improved_conditions = "Malformed hex pattern"
                    was_modified = True
                    modification_type = "malformed_hex_handling"
                    if verbosity_level >= 2 and logger:
                        logger.debug(f"Malformed hex handled: {original_event} → {improved_event} (needs Gen2 optimization)")

        # Handle single character entries (likely corrupted)
        elif improved_event and len(improved_event) == 1 and improved_event.isalpha():
            improved_event = f"Unknown - Single character: {improved_event}"
            improved_conditions = "Possibly corrupted entry"
            was_modified = True
            modification_type = "corrupted_entry_handling"
            if verbosity_level >= 2 and logger:
                logger.debug(f"Corrupted entry handled: {original_event} → {improved_event} (needs Gen2 optimization)")

    except (ValueError, AttributeError, IndexError):
        # If parsing fails, keep original format
        pass

    # Determine if this entry contains JSON data
    has_json_data = json_data is not None

    return improved_event, improved_conditions, json_data, has_json_data, was_modified, modification_type


def determine_log_level(message: str) -> str:
    """Determine log level based on message content patterns"""
    if not message:
        return 'UNKNOWN'

    message_upper = message.upper()

    # Explicit level indicators (check for redundant prefixes)
    if message.startswith('DEBUG:'):
        return 'DEBUG'
    elif message.startswith('INFO:'):
        return 'INFO'
    elif message.startswith('ERROR:') or message.startswith('FAULT:'):
        return 'ERROR'
    elif message.startswith('WARNING:') or message.startswith('WARN:'):
        return 'WARNING'

    # Error patterns
    if any(pattern in message_upper for pattern in [
        'ERROR', 'FAULT', 'FAILED', 'FAILURE', 'CRITICAL', 'ALARM',
        'ABORT', 'EXCEPTION', 'TIMEOUT'
    ]):
        return 'ERROR'

    # Warning patterns
    if any(pattern in message_upper for pattern in [
        'WARNING', 'WARN', 'CAUTION', 'OVERTEMP', 'UNDERVOLT', 'OVERVOLT'
    ]):
        return 'WARNING'

    # State change patterns (important operational states)
    if any(pattern in message_upper for pattern in [
        'RIDING', 'DISARMED', 'CHARGING', 'ARMED', 'STANDBY',
        'POWER ON', 'POWER OFF', 'SLEEP', 'WAKE', 'BOOT',
        'STARTUP', 'SHUTDOWN', 'CONNECTED', 'DISCONNECTED'
    ]):
        return 'STATE'

    # System/informational patterns
    if any(pattern in message_upper for pattern in [
        'MODULE', 'SEVCON', 'CONTACTOR', 'TEMPERATURE', 'VOLTAGE',
        'CURRENT', 'BATTERY', 'MOTOR', 'CONFIG', 'SETTING'
    ]):
        return 'INFO'

    # Debug patterns (verbose/detailed info)
    if any(pattern in message_upper for pattern in [
        'DEBUG', 'TRACE', 'VERBOSE', 'DETAIL'
    ]):
        return 'DEBUG'

    # Default to INFO for unmatched messages
    return 'INFO'


# Levels set by what an event means, for events whose text would otherwise
# reach the keyword match in determine_log_level() with the wrong level.
# Each pattern covers only the events of its rule. Checked in order, on entries the decoder gave no level; an event that
# matches none falls through to determine_log_level().
EVENT_LOG_LEVEL_RULES = tuple((rule, re.compile(pattern), level) for rule, pattern, level in (
    # CAN bus error counters: the controller retries, not a fault on its own.
    ('can-bus-error', r'^CAN\d+ (ACK|BIT\d+|FORM|STUFF|CRC) error\b', 'WARNING'),
    # Charger interface board on/off reports, routine where present.
    ('cib-routine', r'^(Disabling CIB for non-timeout reason|CIB timeout: \d+ ms)', 'INFO'),
    # A legacy charger fault ending (the "fault set" side stays ERROR).
    ('charger-fault-cleared', r'^CHARGER \d+: [A-Za-z]+ fault cleared$', 'INFO'),
    # Stored data unreadable, recovered by resetting to defaults.
    ('read-failed-reset-defaults', r'^(Stats Read Failed, Resetting All Stats to Defaults'
                                   r'|Settings Read Failed, Resetting All Settings to Defaults'
                                   r'|Odometer Read Failed, Resetting to \d+ km)', 'WARNING'),
    # Controller restart to clear a fault.
    ('sevcon-restart', r'^(Restarting Sevcon to clear (cutout fault|charge Fault|Fault)'
                       r'|Sevcon Failed To Fully Precharge)', 'WARNING'),
    # A failed step being retried or recovered.
    ('retrying', r'^(Attempting to recover from Charge Fault'
                 r'|Turn off command mode on RN-?\d+ failed after \d+\s+retries, toggling reset pin'
                 r'|Accelerometer Selftest Failed, retrying'
                 r'|Precharge timeout on mod \d+, retrying)', 'WARNING'),
    # Normal firmware or settings steps; "default" contains "fault".
    ('default-word', r'^(Updating bank bootable/default settings\.\.\.'
                     r'|bank bootable/default settings updated\.'
                     r'|Making bank \d+ default boot bank on BMS \d+'
                     r'|Successfully Reset Settings to Defaults)', 'INFO'),
    # Faults or error counters being cleared.
    ('errors-cleared', r'^(All Errors Cleared\.\.\. Restarting'
                       r'|Faults cleared with clear_fault command'
                       r'|Enabled bms \d+ clear faults flag'
                       r'|Clearing fw update fw_update_failed flag'
                       r'|JIB: Charge Tank resetting errors)', 'INFO'),
    # Normal bootloader step; matched only on "timeout".
    ('watchdog-setup', r'^Setting watchdog timeout to \d+ seconds to allow bootloader time to start', 'INFO'),
    # A Gen3 fault that came and went since the last fault report.
    ('set-and-cleared', r'^Fault set & cleared since last time faults logged: ', 'WARNING'),
    # Contactor opened for a non-critical reason (also inside damaged text).
    ('non-critical-contactor', r'(?i)non critical contactor open', 'WARNING'),
    # Bluetooth module setup; not a vehicle fault.
    ('bluetooth', r'^RN-?\d+ (configuration FAILED|autoconnect sequence failed after \d+\s+retries)', 'WARNING'),
    # Dash communication; not a vehicle fault.
    ('dash-comms', r'^Failed to send nav pkt to dash', 'WARNING'),
    # Why the last reset happened, reported after the reboot: WARNING. For a
    # Hard Fault the crash itself is already logged at ERROR, as "Hard Fault
    # Exception Occured." or "Hard Fault Interrupt Occured.", some entries
    # before this report, so one crash is one Error.
    ('soft-reset-crash', r'^\s*CPU Soft Reset:\s+Hard Fault', 'WARNING'),
    ('soft-reset-other', r'^\s*CPU Soft Reset:\s+(Key cycle from (charge fault|critical error) shutdown'
                         r'|Failed to Hibernate|Hibernate Aborted)', 'WARNING'),
    # ABS warning lamp (Bosch SILA, Sicherheitslampe).
    ('abs-sila', r'^ABS SILA reporting an error', 'WARNING'),
    # MBB type 0x3A, "Low Chassis Isolation N KOhms to cell N": the bike
    # reporting low isolation resistance to the chassis (0-100 kOhms).
    ('low-chassis-isolation', r'^Low Chassis Isolation$', 'WARNING'),
))


def event_rule_log_level(message: str):
    """Level from EVENT_LOG_LEVEL_RULES for the event text, or None."""
    for _rule, pattern, level in EVENT_LOG_LEVEL_RULES:
        if pattern.search(message or ''):
            return level
    return None


def event_log_level(message: str) -> str:
    """Level for an entry the decoder gave none: the event rules, else the
    keyword match in determine_log_level()."""
    return event_rule_log_level(message) or determine_log_level(message)


# noinspection PyMissingOrEmptyDocstring
class BinaryTools:
    """
    Utility class for dealing with serialised data from the Zero's
    """

    TYPES = {
        'int8': 'b',
        'uint8': 'B',
        'int16': 'h',
        'uint16': 'H',
        'int32': 'l',
        'uint32': 'L',
        'int64': 'q',
        'uint64': 'Q',
        'float': 'f',
        'double': 'd',
        'char': 's',
        'bool': '?'
    }

    TYPE_CONVERSIONS = {
        'int8': int,
        'uint8': int,
        'int16': int,
        'uint16': int,
        'int32': int,
        'uint32': int,
        'int64': int,
        'uint64': int,
        'float': float,
        'double': float,
        'char': None,  # chr
        'bool': bool
    }

    @classmethod
    def unpack(cls,
               type_name: str,
               buff: bytearray,
               address: int,
               count=1, offset=0) -> Union[bytearray, int, float, bool]:
        # noinspection PyAugmentAssignment
        buff = buff + bytearray(32)
        type_key = type_name.lower()
        type_char = cls.TYPES[type_key]
        type_convert = cls.TYPE_CONVERSIONS[type_key]
        type_format = '<{}{}'.format(count, type_char)
        unpacked = struct.unpack_from(type_format, buff, address + offset)[0]
        if type_convert:
            # if count > 1:
            #     return [type_convert(each) for each in unpacked]
            # else:
            return type_convert(unpacked)
        else:
            return unpacked

    @staticmethod
    def unescape_block(data):
        start_offset = 0

        escape_offset = data.find(b'\xfe')

        while escape_offset != -1:
            escape_offset += start_offset
            if escape_offset + 1 < len(data):
                if data[escape_offset + 1] == 0:
                    raise UnescapeError(f'0xfe 0x00 pair at offset {escape_offset}')
                data[escape_offset] = data[escape_offset] ^ data[escape_offset + 1] - 1
                data = data[0:escape_offset + 1] + data[escape_offset + 2:]
            start_offset = escape_offset + 1
            escape_offset = data[start_offset:].find(b'\xfe')

        return data

    @staticmethod
    def decode_str(log_text_segment: bytearray, encoding='utf-8') -> str:
        """Decodes UTF-8 strings from a test segment, ignoring any errors"""
        return log_text_segment.decode(encoding=encoding, errors='ignore')

    @classmethod
    def unpack_str(cls, log_text_segment: bytearray, address, count=1, offset=0,
                   encoding='utf-8') -> str:
        """Unpacks and decodes UTF-8 strings from a test segment, ignoring any errors"""
        unpacked = cls.unpack('char', log_text_segment, address, count, offset)
        return cls.decode_str(unpacked.partition(b'\0')[0], encoding=encoding)

    @staticmethod
    def is_printable(bytes_or_str: str) -> bool:
        return all(c in string.printable for c in bytes_or_str)

    @classmethod
    def bms_discharge_level_binary(cls, x):
        # Enhanced BMS discharge decoder with state names and better formatting
        state_names = {
            0x01: 'Bike On',
            0x02: 'Charge',
            0x03: 'Idle'
        }
        return {
            'event': 'BMS Discharge Level',
            'conditions':
                '{AH:03.0f}Ah, SOC:{SOC:3d}%, I:{I:+4.0f}A, State:{STATE}, '
                'LowCell:{L}mV, HighCell:{H}mV, Balance:{B:+4d}mV, UnloadedCell:{l}mV, '
                'PackTemp:{PT:3d}°C, BMSTemp:{BT:3d}°C, PackV:{PV:6.1f}V'.format(
                    AH=trunc(BinaryTools.unpack('uint32', x, 0x06) / 1000000.0),
                    SOC=BinaryTools.unpack('uint8', x, 0x0a),
                    I=trunc(BinaryTools.unpack('int32', x, 0x10) / 1000000.0),
                    STATE=state_names.get(BinaryTools.unpack('uint8', x, 0x0f), f'Unknown({BinaryTools.unpack("uint8", x, 0x0f)})'),
                    L=BinaryTools.unpack('uint16', x, 0x0),
                    H=BinaryTools.unpack('uint16', x, 0x02),
                    B=BinaryTools.unpack('uint16', x, 0x02) - BinaryTools.unpack('uint16', x, 0x0),
                    l=BinaryTools.unpack('uint16', x, 0x14),
                    PT=BinaryTools.unpack('uint8', x, 0x04),
                    BT=BinaryTools.unpack('uint8', x, 0x05),
                    PV=BinaryTools.unpack('uint32', x, 0x0b) / 1000.0)
        }

    @classmethod
    def bms_unknown_type_5(cls, x):
        """BMS Unknown Type 5 - raw hex display"""
        hex_data = ' '.join(f'{b:02x}' for b in x[:min(16, len(x))])
        return {
            'event': 'BMS Unknown Type 5',
            'conditions': f'Unknown: {hex_data}'
        }

    @classmethod
    def bms_unknown_type_14(cls, x):
        """BMS Unknown Type 14 - raw hex display"""
        hex_data = ' '.join(f'{b:02x}' for b in x[:min(16, len(x))])
        return {
            'event': 'BMS Unknown Type 14',
            'conditions': f'Unknown: {hex_data}'
        }

    @classmethod
    def mbb_bt_rx_buffer_overflow(cls, x):
        """MBB BT RX Buffer Overflow"""
        hex_data = ' '.join(f'{b:02x}' for b in x[:min(16, len(x))])
        return {
            'event': 'MBB BT RX Buffer Overflow',
            'conditions': f'Data: {hex_data}'
        }


vin_length = 17
vin_guaranteed_prefix = '538'


def is_vin(vin: str):
    """Whether the string matches a Zero VIN."""
    return (BinaryTools.is_printable(vin)
            and len(vin) == vin_length
            and vin.startswith(vin_guaranteed_prefix))


vin_valid_prefixes = ('538', 'PAG')
vin_charset_re = re.compile(r'^[A-HJ-NPR-Z0-9]{17}$')
# FMVSS 565 / SAE J853 position-9 check digit: weights per position, and
# A-Z -> 1-9 transliteration skipping I/O/Q (never appear in a real VIN,
# reserved to avoid confusion with 1/0).
_vin_check_digit_weights = [8, 7, 6, 5, 4, 3, 2, 10, 0, 9, 8, 7, 6, 5, 4, 3, 2]
_vin_transliteration = {}
for _i, _c in enumerate('ABCDEFGH'):
    _vin_transliteration[_c] = _i + 1
for _i, _c in enumerate('JKLMN'):
    _vin_transliteration[_c] = _i + 1
_vin_transliteration['P'] = 7
_vin_transliteration['R'] = 9
for _i, _c in enumerate('STUVWXYZ'):
    _vin_transliteration[_c] = _i + 2
for _d in '0123456789':
    _vin_transliteration[_d] = int(_d)


def is_valid_vin_checksum(vin: str) -> bool:
    """Full VIN validation: 17-char charset (excludes I/O/Q), a recognized
    Zero WMI prefix (538 or PAG), and a correct FMVSS 565 check digit at
    position 9. Stricter than is_vin() above, which only checks shape -
    used where a false positive would misroute or mislabel a file rather
    than just fail to find one (e.g. distinguishing a genuine Gen3 header
    VIN at a specific byte offset from coincidentally VIN-shaped bytes).
    See analysis/atomicdog_gen3_test.md and analysis/vin_checkdigit.md."""
    if not vin or len(vin) != vin_length:
        return False
    vin = vin.upper()
    if not vin_charset_re.match(vin):
        return False
    if not vin.startswith(vin_valid_prefixes):
        return False
    try:
        total = sum(_vin_transliteration[c] * w
                    for c, w in zip(vin, _vin_check_digit_weights))
    except KeyError:
        return False
    remainder = total % 11
    check_digit = 'X' if remainder == 10 else str(remainder)
    return check_digit == vin[8]


# noinspection PyMissingOrEmptyDocstring
class LogFile:
    """
    Wrapper for our raw log file
    """

    def __init__(self, file_path: str, logger=None):
        self.file_path = file_path
        self._data = bytearray()
        self.reload()
        self.log_type = self.get_log_type()
        self.has_classic_vin = self.get_has_classic_vin()

    def reload(self):
        with open(self.file_path, 'rb') as f:
            self._data = bytearray(f.read())

    def index_of_sequence(self, sequence, start=None):
        try:
            return self._data.index(sequence, start)
        except ValueError:
            return None

    def indexes_of_sequence(self, sequence, start=None):
        result = []
        last_index = self.index_of_sequence(sequence, start)
        while last_index is not None:
            result.append(last_index)
            last_index = self.index_of_sequence(sequence, last_index + 1)
        return result

    def unpack(self, type_name, address, count=1, offset=0):
        return BinaryTools.unpack(type_name, self._data, address + offset,
                                  count=count)

    def decode_str(self, address, count=1, offset=0, encoding='utf-8'):
        return BinaryTools.decode_str(BinaryTools.unpack('char', self._data, address + offset,
                                                         count=count), encoding=encoding)

    def unpack_str(self, address, count=1, offset=0, encoding='utf-8') -> str:
        """Unpacks and decodes UTF-8 strings from a test segment, ignoring any errors"""
        unpacked = self.unpack('char', address, count, offset)
        return BinaryTools.decode_str(unpacked.partition(b'\0')[0], encoding=encoding)

    def is_printable(self, address, count=1, offset=0) -> bool:
        unpacked = self.unpack('char', address, count, offset).decode('utf-8', 'ignore')
        return BinaryTools.is_printable(unpacked) and len(unpacked) == count

    def extract(self, start_address, length, offset=0):
        return self._data[start_address + offset:
                          start_address + length + offset]

    def raw(self):
        return bytearray(self._data)

    log_type_mbb = 'MBB'
    log_type_bms = 'BMS'
    log_type_unknown = 'Unknown Type'

    def get_log_type(self):
        # FST/Gen3 files: the device name in the un-escaped header entry, so
        # an escape byte or a byte lost in download does not change the type.
        if Gen2.is_fst_platform_file(self._data):
            fst_type = Gen2.fst_log_type(self._data)
            if fst_type:
                return fst_type
        log_type = None
        if self.is_printable(0x000, count=3):
            log_type = self.unpack_str(0x000, count=3)
        elif self.is_printable(0x00d, count=3):
            log_type = self.unpack_str(0x00d, count=3)
        elif self.log_type_mbb in self.file_path.upper():
            log_type = self.log_type_mbb
        elif self.log_type_bms in self.file_path.upper():
            log_type = self.log_type_bms
        if log_type not in [self.log_type_mbb, self.log_type_bms]:
            log_type = self.log_type_unknown
        return log_type

    def is_mbb(self):
        return self.log_type == self.log_type_mbb

    def is_bms(self):
        return self.log_type == self.log_type_bms

    def is_unknown(self):
        return self.log_type == self.log_type_unknown

    def get_has_classic_vin(self):
        """True if a real, FMVSS 565 checksum-valid VIN sits at either
        known classic-layout offset (0x240 or 0x252), independent of
        get_log_type()'s own fragile magic-string/filename detection.
        Guarded by size the same way get_version_and_header()'s own
        _legacy_vin_present() is: these offsets are only meaningful, and
        only safe to read, on the classic 262144-byte layout. A file
        this returns True for is, by construction, one
        get_version_and_header() would also classify REV0/REV1 (it uses
        the same two offsets to do so) - this only exists so dispatch
        can use that same fact when log_type's own detection missed it."""
        if len(self._data) < 0x252 + vin_length:
            return False
        v0 = self.unpack_str(0x240, count=vin_length)
        v1 = self.unpack_str(0x252, count=vin_length)
        return is_valid_vin_checksum(v0) or is_valid_vin_checksum(v1)

    def get_filename_vin(self):
        """The first VIN in the file name that passes the check digit
        (is_valid_vin_checksum), upper-cased, or None. File names are
        user-supplied, so a shape match alone is not used."""
        return filename_vin(os.path.basename(self.file_path))


_vin_window_re = re.compile(r'(?=([A-HJ-NPR-Z0-9]{17}))')


def filename_vin(name: str):
    """The first 17-character run in name that is a valid VIN, or None."""
    for candidate in _vin_window_re.findall((name or '').upper()):
        if is_valid_vin_checksum(candidate):
            return candidate
    return None


def convert_mv_to_v(milli_volts: int) -> float:
    return milli_volts / 1000.0


def convert_ratio_to_percent(numerator: Union[int, float], denominator: Union[int, float]) -> float:
    return numerator * 100 / denominator if denominator != 0 else 0


def convert_bit_to_on_off(bit: int) -> str:
    return 'On' if bit else 'Off'


def hex_of_value(value):
    if isinstance(value, str):
        return value
    if isinstance(value, float):
        return value.hex()
    if isinstance(value, bytearray):
        return value.hex()
    if isinstance(value, bytes):
        return value.hex()
    return str(value)


def display_bytes_hex(x: Union[List[int], bytearray, bytes, str]):
    byte_values = bytearray(x, 'utf8') if isinstance(x, str) else x
    return ' '.join(['0x{:02x}'.format(c) for c in byte_values])


EMPTY_CSV_VALUE = ''
CSV_DELIMITER = ';'


def print_value_tabular(value, omit_units=False):
    """Stringify the value for CSV/TSV; treat None as empty text."""
    if value is None:
        return EMPTY_CSV_VALUE
    if isinstance(value, str) and not BinaryTools.is_printable(value):
        return display_bytes_hex(value)
    if isinstance(value, int):
        return str(value)
    if isinstance(value, bytearray):
        return display_bytes_hex(value)
    if isinstance(value, float):
        return '{0:.2f}'.format(value)
    if omit_units and value is str:
        matches = re.match(r"^([0-9.]+)\s*([A-Za-z]+)$", value)
        if matches:
            return matches.group(1)

    # Clean up string values to be CSV-safe
    result = str(value)
    if isinstance(value, str):
        # Replace problematic characters that break CSV parsing
        result = result.replace('\t', ' ').replace('\n', ' ').replace('\r', ' ')
        result = result.replace(';', ':')  # Replace CSV delimiter
        # Remove non-printable characters except spaces
        result = ''.join(c for c in result if c.isprintable() or c == ' ')
        result = result.strip()

    return result


class Gen2:
    # Standing convention for how undecoded or destroyed bytes render, used by
    # every decoder that carries a raw_hex field or a corrupted span (state
    # snapshot, charger info, vehicle state telemetry tiers, and the
    # page-aware BMS walker). Two distinct cases:
    #
    # - Undecoded: bytes a decoder never attempted to interpret. Kept as a
    #   structured_data['raw_hex'] hex string (unchanged, still the real,
    #   machine-readable field JSON/CSV output sees); text output renders it
    #   as a bracketed hex dump via undecoded_hex_display().
    # - Corrupted: bytes destroyed by the FST/Gen3 BMS page marker
    #   (analysis/pattern_00f0ff00_entries_and_ecuid_outliers.md) - there is
    #   nothing to hex-dump. mark_bytes_corrupted() sets two real fields,
    #   structured_data['bytes_corrupted'] and ['corrupted_byte_count']; text
    #   output renders them as a distinct tag via corrupted_span_display().
    # - Field corrupted: a single decoded field (not the whole entry) whose
    #   own source bytes overlap the page marker. The original bytes are gone, so the
    #   value cannot be recovered or verified and is withheld rather than
    #   shown. The entry's type and timestamp are
    #   intact and every other field is trustworthy, so this is deliberately
    #   not bytes_corrupted (that flag means the entry itself is
    #   destroyed). The field's value is set to None (renders as an empty
    #   cell in tabular output, `null` in JSON) and its name is recorded in
    #   structured_data['corrupted_fields']; text output renders that list
    #   as a distinct tag, in the same "{corrupted: ...}" style as the
    #   entry-level tag above, via corrupted_fields_display().
    #
    # All three tags are produced centrally by the txt emitter's
    # format_structured_data() (LogData.emit_zero_compatible_decoding), which
    # every decoder using these fields relies on rather than formatting its
    # own text. This is a text-output/structured_data convention only - it
    # does not touch emit_json_decoding, which already renders structured_data
    # verbatim.
    @staticmethod
    def undecoded_hex_display(raw_bytes) -> str:
        return '{undecoded hex: %s}' % ' '.join('%02x' % b for b in raw_bytes)

    @staticmethod
    def corrupted_span_display(byte_count: int) -> str:
        return '{corrupted: %d bytes lost}' % byte_count

    @staticmethod
    def mark_bytes_corrupted(structured_data: dict, byte_count: int) -> None:
        structured_data['bytes_corrupted'] = True
        structured_data['corrupted_byte_count'] = byte_count

    @staticmethod
    def corrupted_fields_display(field_names) -> str:
        return '{corrupted: %s}' % ', '.join(field_names)

    @classmethod
    def timestamp_from_event(cls, unescaped_block, use_local_time=True, timezone_offset=None):
        timestamp = BinaryTools.unpack('uint32', unescaped_block, 0x01)
        if timestamp > 0xfff:
            # Apply timezone offset and use GMT to avoid double timezone conversion
            adjusted_timestamp = timestamp + (timezone_offset or 0)
            timestamp_corrected = gmtime(adjusted_timestamp)
            return strftime(ZERO_TIME_FORMAT, timestamp_corrected)
        else:
            return str(timestamp)

    @classmethod
    def interpolate_missing_timestamps(cls, entries_with_metadata, logger=None):
        """
        Improve missing timestamp detection by interpolating from neighboring entries.

        Args:
            entries_with_metadata: List of tuples (sort_timestamp, entry_payload, entry_num)
            logger: Optional logger for debugging

        Returns:
            List of tuples with improved timestamps
        """
        if not entries_with_metadata:
            return entries_with_metadata

        improved_entries = []

        # First pass: identify entries with valid and invalid timestamps
        for i, (sort_timestamp, entry_payload, entry_num) in enumerate(entries_with_metadata):
            time_str = entry_payload.get('time', '0')
            has_valid_timestamp = not time_str.isdigit() and sort_timestamp > 0

            improved_entries.append({
                'index': i,
                'sort_timestamp': sort_timestamp,
                'entry_payload': entry_payload,
                'entry_num': entry_num,
                'has_valid_timestamp': has_valid_timestamp,
                'original_time_str': time_str
            })

        # Second pass: interpolate missing timestamps
        for i, entry in enumerate(improved_entries):
            if not entry['has_valid_timestamp']:
                # Find nearest valid timestamps before and after
                before_entry = None
                after_entry = None

                # Look backwards for valid timestamp
                for j in range(i - 1, -1, -1):
                    if improved_entries[j]['has_valid_timestamp']:
                        before_entry = improved_entries[j]
                        break

                # Look forwards for valid timestamp
                for j in range(i + 1, len(improved_entries)):
                    if improved_entries[j]['has_valid_timestamp']:
                        after_entry = improved_entries[j]
                        break

                # Interpolate timestamp if we have neighbors
                interpolated_timestamp = None
                interpolated_time_str = None

                if before_entry and after_entry:
                    # Interpolate between two valid timestamps
                    before_ts = before_entry['sort_timestamp']
                    after_ts = after_entry['sort_timestamp']
                    before_entry_num = before_entry['entry_num']
                    after_entry_num = after_entry['entry_num']
                    current_entry_num = entry['entry_num']

                    # Calculate position ratio based on entry numbers
                    if after_entry_num != before_entry_num:
                        ratio = (current_entry_num - before_entry_num) / (after_entry_num - before_entry_num)
                        interpolated_timestamp = before_ts + ratio * (after_ts - before_ts)
                    else:
                        interpolated_timestamp = before_ts

                elif before_entry:
                    # Extrapolate from previous entry (assume 1 second interval)
                    entry_gap = entry['entry_num'] - before_entry['entry_num']
                    interpolated_timestamp = before_entry['sort_timestamp'] + entry_gap

                elif after_entry:
                    # Extrapolate from next entry (assume 1 second interval)
                    entry_gap = after_entry['entry_num'] - entry['entry_num']
                    interpolated_timestamp = after_entry['sort_timestamp'] - entry_gap

                # Apply interpolated timestamp if we calculated one
                if interpolated_timestamp and interpolated_timestamp > 0:
                    try:
                        from datetime import datetime
                        interpolated_dt = datetime.fromtimestamp(interpolated_timestamp)
                        interpolated_time_str = interpolated_dt.strftime(ZERO_TIME_FORMAT)

                        # Update the entry
                        entry['sort_timestamp'] = interpolated_timestamp
                        entry['entry_payload']['time'] = interpolated_time_str
                        entry['has_valid_timestamp'] = True

                        if logger:
                            logger.debug('Interpolated timestamp for entry %d: %s (was: %s)',
                                       entry['entry_num'] + 1, interpolated_time_str, entry['original_time_str'])
                    except:
                        # If interpolation fails, keep original
                        pass

        # Return in the original format
        return [(entry['sort_timestamp'], entry['entry_payload'], entry['entry_num'])
                for entry in improved_entries]

    @classmethod
    def bms_discharge_level(cls, x):
        bike_states = {
            0x01: 'Bike On',
            0x02: 'Charge',
            0x03: 'Idle'
        }

        # Extract raw data once from binary
        structured_data = {
            'amp_hours': trunc(BinaryTools.unpack('uint32', x, 0x06) / 1000000.0),
            'state_of_charge_percent': BinaryTools.unpack('uint8', x, 0x0a),
            'current_amps': trunc(BinaryTools.unpack('int32', x, 0x10) / 1000000.0),
            'voltage_low_cell_volts': BinaryTools.unpack('uint16', x, 0x0) / 1000.0,
            'voltage_unloaded_cell_volts': BinaryTools.unpack('uint16', x, 0x14) / 1000.0,
            'voltage_high_cell_volts': BinaryTools.unpack('uint16', x, 0x02) / 1000.0,
            'voltage_balance_mv': BinaryTools.unpack('uint16', x, 0x02) - BinaryTools.unpack('uint16', x, 0x0),
            'pack_temp_celsius': BinaryTools.unpack('uint8', x, 0x04),
            'bms_temp_celsius': BinaryTools.unpack('uint8', x, 0x05),
            'pack_voltage_volts': BinaryTools.unpack('uint32', x, 0x0b) / 1000.0,
            'pack_voltage_mv': BinaryTools.unpack('uint32', x, 0x0b),  # For backward compatibility
            'mode': bike_states.get(BinaryTools.unpack('uint8', x, 0x0f))
        }

        # Generate legacy conditions string for backward compatibility
        legacy_conditions = (
            '{AH:03.0f} AH, SOC:{SOC:3d}%, I:{I:3.0f}A, L:{L:4.2f}V, l:{l:4.2f}V, H:{H:4.2f}V, B:{B:03d}mV, '
            'PT:{PT:03d}C, BT:{BT:03d}C, PV:{PV:6.1f}V, M:{M}').format(
                AH=structured_data['amp_hours'],
                SOC=structured_data['state_of_charge_percent'],
                I=structured_data['current_amps'],
                L=structured_data['voltage_low_cell_volts'],
                l=structured_data['voltage_unloaded_cell_volts'],
                H=structured_data['voltage_high_cell_volts'],
                B=structured_data['voltage_balance_mv'],
                PT=structured_data['pack_temp_celsius'],
                BT=structured_data['bms_temp_celsius'],
                PV=structured_data['pack_voltage_volts'],
                M=structured_data['mode']
            )

        return {
            'event': 'Discharge level',
            'structured_data': structured_data,  # NEW: Direct structured data
            'conditions': legacy_conditions  # LEGACY: For backward compatibility
        }

    @classmethod
    def bms_storage_stats(cls, x):
        """Type 0x0F: BMS long-term-storage (LTSM) stats record, 10 bytes.

        Written roughly every 12 hours while the pack sits in long-term
        storage mode, directly after the firmware's own "LTSM stats: ...
        Num bal res active: N" debug string and directly before a type 0x3
        discharge-level record. Full-dataset evidence:
        analysis/type_0xF_decode.md.

        Decodes only what was confirmed across the whole population:
        - byte 2: balance resistors active, equal to the preceding LTSM
          string's "Num bal res active" value in every testable record
        - bytes 3-4 / 5-6: low / high cell voltage (mV), identical to the
          paired 0x3 record's own low/high cell fields in every testable
          record
        - bytes 7-8: uint16 high minus low (mV), always exactly H - L
        - byte 9: BMS temperature (degrees C), identical to the paired
          0x3 record's BMS temperature byte
        Bytes 0 and 1 (each always 1-28, never equal to each other) are
        not identified and stay in raw_hex with the rest of the payload.
        Any other length falls back to unhandled_entry_format().
        """
        if len(x) != 10:
            return cls.unhandled_entry_format(0x0f, x)

        low_mv = BinaryTools.unpack('uint16', x, 0x03)
        high_mv = BinaryTools.unpack('uint16', x, 0x05)
        structured_data = {
            'balance_resistors_active': BinaryTools.unpack('uint8', x, 0x02),
            'voltage_low_cell_volts': low_mv / 1000.0,
            'voltage_high_cell_volts': high_mv / 1000.0,
            'voltage_balance_mv': BinaryTools.unpack('uint16', x, 0x07),
            'bms_temp_celsius': BinaryTools.unpack('uint8', x, 0x09),
            'raw_hex': bytes(x).hex(),
        }
        return {
            'event': 'BMS Long Term Storage Stats',
            'conditions': 'Bal res active: {R}, L:{L:4.3f}V, H:{H:4.3f}V, B:{B:03d}mV, BT:{BT:03d}C'.format(
                R=structured_data['balance_resistors_active'],
                L=structured_data['voltage_low_cell_volts'],
                H=structured_data['voltage_high_cell_volts'],
                B=structured_data['voltage_balance_mv'],
                BT=structured_data['bms_temp_celsius']),
            'structured_data': structured_data
        }

    @classmethod
    def bms_charge_event_fields(cls, x):
        return {
            'AH': trunc(BinaryTools.unpack('uint32', x, 0x06) / 1000000.0),
            'B': BinaryTools.unpack('uint16', x, 0x02) - BinaryTools.unpack('uint16', x, 0x0),
            'L': BinaryTools.unpack('uint16', x, 0x00) / 1000.0,  # Convert to volts
            'H': BinaryTools.unpack('uint16', x, 0x02) / 1000.0,  # Convert to volts
            'PT': BinaryTools.unpack('uint8', x, 0x04),
            'BT': BinaryTools.unpack('uint8', x, 0x05),
            'SOC': BinaryTools.unpack('uint8', x, 0x0a),
            'PV': BinaryTools.unpack('uint32', x, 0x0b) / 1000.0  # Convert to volts
        }

    @classmethod
    def bms_charge_full(cls, x):
        # Extract raw binary data once into structured format
        fields = cls.bms_charge_event_fields(x)

        # Build structured data dictionary with descriptive names
        structured_data = {
            'amp_hours': fields['AH'],
            'state_of_charge_percent': fields['SOC'],
            'voltage_low_cell_volts': fields['L'],
            'voltage_high_cell_volts': fields['H'],
            'voltage_balance_mv': fields['B'],
            'pack_temp_celsius': fields['PT'],
            'bms_temp_celsius': fields['BT'],
            'pack_voltage_volts': fields['PV'],
            'event_type': 'charge_complete'
        }

        # Generate legacy conditions string for backward compatibility
        legacy_conditions = (
            '{AH:03.0f} AH, SOC: {SOC}%,         L:{L:4.2f}V,         H:{H:4.2f}V, B:{B:03d}mV, '
            'PT:{PT:03d}C, BT:{BT:03d}C, PV:{PV:6.1f}V').format_map(fields)

        return {
            'event': 'Charged To Full',
            'structured_data': structured_data,  # NEW: Direct structured data
            'conditions': legacy_conditions  # LEGACY: For backward compatibility
        }

    @classmethod
    def bms_discharge_low(cls, x):
        # Extract raw binary data once into structured format
        fields = cls.bms_charge_event_fields(x)

        # Build structured data dictionary with descriptive names
        structured_data = {
            'amp_hours': fields['AH'],
            'state_of_charge_percent': fields['SOC'],
            'voltage_low_cell_volts': fields['L'],
            'voltage_high_cell_volts': fields['H'],
            'voltage_balance_mv': fields['B'],
            'pack_temp_celsius': fields['PT'],
            'bms_temp_celsius': fields['BT'],
            'pack_voltage_volts': fields['PV'],
            'event_type': 'discharge_low'
        }

        # Generate legacy conditions string for backward compatibility
        legacy_conditions = (
            '{AH:03.0f} AH, SOC:{SOC:3d}%,         L:{L:4.2f}V,         H:{H:4.2f}V, B:{B:03d}mV, '
            'PT:{PT:03d}C, BT:{BT:03d}C, PV:{PV:6.1f}V').format_map(fields)

        return {
            'event': 'Discharged To Low',
            'structured_data': structured_data,  # NEW: Direct structured data
            'conditions': legacy_conditions  # LEGACY: For backward compatibility
        }

    @classmethod
    def bms_system_state(cls, x):
        return {
            'event': 'System Turned ' + convert_bit_to_on_off(BinaryTools.unpack('bool', x, 0x0))
        }

    @classmethod
    def bms_soc_adj_voltage(cls, x):
        # Extract binary data once
        old_uah = BinaryTools.unpack('uint32', x, 0x00)
        old_soc = BinaryTools.unpack('uint8', x, 0x04)
        new_uah = BinaryTools.unpack('uint32', x, 0x05)
        new_soc = BinaryTools.unpack('uint8', x, 0x09)
        low_cell_mv = BinaryTools.unpack('uint16', x, 0x0a)

        # Build structured data
        structured_data = {
            'old_capacity_microamp_hours': old_uah,
            'old_state_of_charge_percent': old_soc,
            'new_capacity_microamp_hours': new_uah,
            'new_state_of_charge_percent': new_soc,
            'low_cell_voltage_millivolts': low_cell_mv,
            'capacity_change_microamp_hours': new_uah - old_uah,
            'soc_change_percent': new_soc - old_soc
        }

        # Generate legacy conditions string for backward compatibility
        legacy_conditions = ('old:   {old}uAH (soc:{old_soc}%), '
                           'new:   {new}uAH (soc:{new_soc}%), '
                           'low cell: {low} mV').format(
                              old=old_uah, old_soc=old_soc,
                              new=new_uah, new_soc=new_soc,
                              low=low_cell_mv)

        return {
            'event': 'SOC adjusted for voltage',
            'structured_data': structured_data,
            'conditions': legacy_conditions
        }

    @classmethod
    def bms_curr_sens_zero(cls, x):
        # Extract binary data once
        old_mv = BinaryTools.unpack('uint16', x, 0x00)
        new_mv = BinaryTools.unpack('uint16', x, 0x02)
        corrfact = BinaryTools.unpack('uint8', x, 0x04)

        # Build structured data
        structured_data = {
            'old_value_millivolts': old_mv,
            'new_value_millivolts': new_mv,
            'correction_factor': corrfact,
            'old_value_volts': old_mv / 1000.0,
            'new_value_volts': new_mv / 1000.0,
            'adjustment_millivolts': new_mv - old_mv
        }

        # Generate legacy conditions string for backward compatibility
        legacy_conditions = 'old: {old}mV, new: {new}mV, corrfact: {corrfact}'.format(
            old=old_mv, new=new_mv, corrfact=corrfact
        )

        return {
            'event': 'Current Sensor Zeroed',
            'structured_data': structured_data,
            'conditions': legacy_conditions
        }

    @classmethod
    def bms_state(cls, x):
        entering_hibernate = BinaryTools.unpack('bool', x, 0x0)
        return {
            'event': ('Entering' if entering_hibernate else 'Exiting') + ' Hibernate'
        }

    @classmethod
    def bms_isolation_fault(cls, x):
        # Extract binary data once
        resistance_ohms = BinaryTools.unpack('uint32', x, 0x00)
        cell_number = BinaryTools.unpack('uint8', x, 0x04)

        # Build structured data
        structured_data = {
            'resistance_ohms': resistance_ohms,
            'cell_number': cell_number,
            'resistance_kiloohms': resistance_ohms / 1000.0,
            'resistance_megaohms': resistance_ohms / 1000000.0,
            'is_low_resistance': resistance_ohms < 1000000,  # Less than 1 megaohm is concerning
            'fault_severity': 'critical' if resistance_ohms < 100000 else 'warning' if resistance_ohms < 1000000 else 'info'
        }

        # Generate legacy conditions string for backward compatibility
        legacy_conditions = '{ohms} ohms to cell {cell}'.format(
            ohms=resistance_ohms, cell=cell_number
        )

        return {
            'event': 'Chassis Isolation Fault',
            'structured_data': structured_data,
            'conditions': legacy_conditions
        }

    @classmethod
    def mbb_throttle_enable_wire_disable(cls, x):
        """Type 0x10 in MBB files only: "BMS Throt En Wire Disable  vpack =
        %lumV, thr_en = %lumV", 8 bytes: uint32 LE vpack mV, uint32 LE
        thr_en mV. Classic MBB firmware's own name for this type id, a
        namespace collision with the BMS-side 0x10 (bms_state, "Entering"/
        "Exiting Hibernate") - the two decoders differ, and which one runs
        depends on the file's own log_type, resolved in _entry_parsers()."""
        if len(x) != 8:
            return cls.unhandled_entry_format(0x10, x)
        vpack_volt = convert_mv_to_v(BinaryTools.unpack('uint32', x, 0x00))
        thr_en_volt = convert_mv_to_v(BinaryTools.unpack('uint32', x, 0x04))
        return {
            'event': 'BMS Throt En Wire Disable',
            'structured_data': {
                'vpack_voltage_volts': vpack_volt,
                'thr_en_voltage_volts': thr_en_volt,
            },
            'conditions': 'vpack: {v:.3f}V, thr_en: {t:.3f}V'.format(v=vpack_volt, t=thr_en_volt),
        }

    @classmethod
    def mbb_throttle_enable_wire_reenable(cls, x):
        """Type 0x11 in MBB files only: "BMS Throt Wire Re-enable   vpack =
        %lumV, thr_en = %lumV", same 8-byte layout as
        mbb_throttle_enable_wire_disable(). Namespace collision with the
        BMS-side 0x11 (bms_isolation_fault, "Chassis Isolation Fault");
        routed by log_type in _entry_parsers()."""
        if len(x) != 8:
            return cls.unhandled_entry_format(0x11, x)
        vpack_volt = convert_mv_to_v(BinaryTools.unpack('uint32', x, 0x00))
        thr_en_volt = convert_mv_to_v(BinaryTools.unpack('uint32', x, 0x04))
        return {
            'event': 'BMS Throt Wire Re-enable',
            'structured_data': {
                'vpack_voltage_volts': vpack_volt,
                'thr_en_voltage_volts': thr_en_volt,
            },
            'conditions': 'vpack: {v:.3f}V, thr_en: {t:.3f}V'.format(v=vpack_volt, t=thr_en_volt),
        }

    @classmethod
    def mbb_system_information(cls, x):
        """Type 0xfb "System Information". LOG_STRUCTURE.md documents this
        as an identifier, VIN, serial numbers and firmware version, once
        per log session, decoded here as a regular entry-stream payload
        rather than a fixed file offset - the same data
        the Gen3 header decode already reads via `get_version_and_header()`
        for files where its own two candidate offsets validate, now
        reachable through the entry stream instead.

        Written by both MBB and BMS firmware under this same type id
        with genuinely different payloads, confirmed against real
        logs rather than assumed from the field names: MBB's copy
        carries the vehicle VIN behind a 4-byte 'MBB\\0' self-identifier;
        BMS's carries no VIN anywhere in the payload, a 'BMS\\0'
        identifier instead, and its own board serial/firmware part
        number in different field positions. Only the MBB shape is
        decoded here. Gated on the payload's own identifier bytes, not
        the file's log_type, so a genuinely-MBB 0xfb entry inside an
        Unknown Type file still decodes without a separate file-level
        check; a 'BMS\\0'-identified or unrecognized payload falls back
        to the existing raw-hex report unchanged, matching
        _entry_parsers()'s file-type-aware convention for 0x10/0x11
        without needing log_type threaded in here too, since this entry
        identifies its own writer directly.

        Field offsets shift by one byte together (0 or +1, mirroring
        the Gen3 header decode's own 0x29/0x2A search) depending on
        firmware variant. A separate hash-style 'Firmware build' field
        the Gen3 header decode also reads is deliberately not decoded
        here: confirmed on 7 real files, its position drifts relative to
        a preceding variable-length field whenever that field's raw
        bytes need escape-byte unstuffing - a narrow, real gap, not
        implemented rather than guessed at.
        """
        shift = None
        for candidate_shift in (0, 1):
            offset = 6 + candidate_shift
            if bytes(x[offset:offset + 4]) == b'MBB\x00':
                shift = candidate_shift
                break
        if shift is None:
            return cls.unhandled_entry_format(0xfb, x)

        try:
            vin_candidate = BinaryTools.unpack_str(x, 34 + shift, count=vin_length)
        except Exception:
            return cls.unhandled_entry_format(0xfb, x)
        if not is_valid_vin_checksum(vin_candidate):
            return cls.unhandled_entry_format(0xfb, x)
        vin = vin_candidate.upper()

        structured_data = {'vin': vin}

        try:
            model = BinaryTools.unpack_str(x, 18 + shift, count=16)
            structured_data['model'] = model if model and BinaryTools.is_printable(model) else 'Unknown'
        except Exception:
            structured_data['model'] = 'Unknown'

        try:
            serial = BinaryTools.unpack_str(x, 53 + shift, count=16)
            structured_data['serial_number'] = serial if serial and BinaryTools.is_printable(serial) else 'Unknown'
        except Exception:
            structured_data['serial_number'] = 'Unknown'

        try:
            fw_version = BinaryTools.unpack_str(x, 85 + shift, count=16)
            structured_data['firmware_version'] = fw_version if fw_version and BinaryTools.is_printable(fw_version) else 'Unknown'
        except Exception:
            structured_data['firmware_version'] = 'Unknown'

        try:
            structured_data['board_rev'] = BinaryTools.unpack('uint8', x, 94 + shift)
        except Exception:
            structured_data['board_rev'] = 'Unknown'

        try:
            structured_data['firmware_rev'] = BinaryTools.unpack('uint8', x, 96 + shift)
        except Exception:
            structured_data['firmware_rev'] = 'Unknown'

        conditions = 'VIN: {vin}, Serial: {serial}, Firmware: {fw}'.format(
            vin=vin, serial=structured_data['serial_number'], fw=structured_data['firmware_version'])

        return {
            'event': 'System Information',
            'structured_data': structured_data,
            'conditions': conditions,
        }

    @classmethod
    def bms_reflash(cls, x):
        # Extract binary data once
        revision = BinaryTools.unpack('uint8', x, 0x00)
        build_str = BinaryTools.unpack_str(x, 0x01, 20)

        # Build structured data
        structured_data = {
            'revision': revision,
            'build_string': build_str,
            'revision_hex': f'0x{revision:02X}',
            'is_printable_build': all(c.isprintable() for c in build_str),
            'build_length': len(build_str.rstrip('\x00'))
        }

        # Generate legacy conditions string for backward compatibility
        legacy_conditions = 'Revision {rev}, Built {build}'.format(
            rev=revision, build=build_str
        )

        return {
            'event': 'BMS Reflash',
            'structured_data': structured_data,
            'conditions': legacy_conditions
        }

    @classmethod
    def bms_change_can_id(cls, x):
        return {
            'event': 'Changed CAN Node ID',
            'conditions': 'old: {old:02d}, new: {new:02d}'.format(
                old=BinaryTools.unpack('uint8', x, 0x00),
                new=BinaryTools.unpack('uint8', x, 0x01))
        }

    @classmethod
    def bms_contactor_state(cls, x):
        # Extract raw binary data once into structured format
        is_closed = BinaryTools.unpack('bool', x, 0x0)
        pack_voltage = BinaryTools.unpack('uint32', x, 0x01)
        switched_voltage = BinaryTools.unpack('uint32', x, 0x05)
        discharge_current = BinaryTools.unpack('int32', x, 0x09)

        # Convert to display units
        pack_voltage_v = pack_voltage / 1000.0
        switched_voltage_v = switched_voltage / 1000.0
        discharge_current_a = discharge_current / 1000.0
        precharge_percent = convert_ratio_to_percent(switched_voltage, pack_voltage)

        # Build structured data dictionary
        structured_data = {
            'contactor_state': 'closed' if is_closed else 'opened',
            'pack_voltage_volts': pack_voltage_v,
            'switched_voltage_volts': switched_voltage_v,
            'precharge_percent': precharge_percent,
            'discharge_current_amps': discharge_current_a,
            'pack_voltage_mv': pack_voltage,
            'switched_voltage_mv': switched_voltage,
            'discharge_current_ma': discharge_current
        }

        # Generate legacy conditions string for backward compatibility
        legacy_conditions = (
            'Pack V: {pv:6.1f}V, '
            'Switched V: {sv:6.1f}V, '
            'Prechg Pct: {pc:2.0f}%, '
            'Dischg Cur: {dc:4.0f}A').format(
                pv=pack_voltage_v,
                sv=switched_voltage_v,
                pc=precharge_percent,
                dc=discharge_current_a)

        return {
            'event': 'Contactor was ' + ('Closed' if is_closed else 'Opened'),
            'structured_data': structured_data,  # NEW: Direct structured data
            'conditions': legacy_conditions  # LEGACY: For backward compatibility
        }

    @classmethod
    def bms_discharge_cut(cls, x):
        # Extract binary data once
        cut_byte = BinaryTools.unpack('uint8', x, 0x00)
        cut_pct = round((cut_byte / 255) * 100)  # JS parser formula

        # Build structured data
        structured_data = {
            'cutback_percent': cut_pct,
            'cutback_raw_value': cut_byte,
            'cutback_ratio': cut_byte / 255.0
        }

        # Generate legacy conditions string for backward compatibility
        legacy_conditions = '{cut:2d}%'.format(cut=cut_pct)

        return {
            'event': 'Discharge Cutback',
            'structured_data': structured_data,
            'conditions': legacy_conditions
        }

    @classmethod
    def bms_contactor_drive(cls, x):
        # Extract binary data once
        pack_voltage_raw = BinaryTools.unpack('uint32', x, 0x01)
        switched_voltage_raw = BinaryTools.unpack('uint32', x, 0x05)
        duty_cycle = BinaryTools.unpack('uint8', x, 0x09)

        # Convert millivolts to volts for display
        pack_voltage_v = pack_voltage_raw / 1000.0
        switched_voltage_v = switched_voltage_raw / 1000.0

        # Build structured data
        structured_data = {
            'pack_voltage_volts': pack_voltage_v,
            'switched_voltage_volts': switched_voltage_v,
            'duty_cycle_percent': duty_cycle,
            'pack_voltage_millivolts': pack_voltage_raw,
            'switched_voltage_millivolts': switched_voltage_raw,
            'voltage_difference_volts': abs(pack_voltage_v - switched_voltage_v)
        }

        # Generate legacy conditions string for backward compatibility
        legacy_conditions = 'Pack V: {pv:6.1f}V, Switched V: {sv:6.1f}V, Duty Cycle: {dc}%'.format(
            pv=pack_voltage_v,
            sv=switched_voltage_v,
            dc=duty_cycle
        )

        return {
            'event': 'Contactor drive turned on',
            'structured_data': structured_data,
            'conditions': legacy_conditions
        }

    @classmethod
    def gen3_debug_message(cls, x):
        """Type 0xFD on the FST path. The payload starts with the 6-byte entry
        prefix (see fst_entry_prefix: u32 sub-second microseconds, u8 sequence
        counter, i8 UTC offset in hours) and the NUL-terminated message follows
        it, so the message is read from byte 6 and then handled exactly as
        debug_message() handles legacy text. A payload whose first four bytes
        are not a plausible sub-second value has no such prefix and goes to
        debug_message() unchanged: legacy-platform ring-buffer logs are also
        log_version REV3, and their 0xFD entries are plain text."""
        if len(x) <= 6 or cls.fst_entry_prefix(x)['subsecond_us'] > cls.FST_SUBSECOND_MAX_US:
            return cls.debug_message(x)
        return cls.debug_message(x[6:])

    @classmethod
    def debug_message(cls, x):
        # Extract the debug message string
        message = BinaryTools.unpack_str(x, 0x0, count=len(x) - 1)

        log_level = None

        # Check if this is a SOC data message and optimize it directly
        if message.startswith('SOC:'):
            log_level = 'STATE'
            soc_data = message[4:]  # Remove 'SOC:' prefix
            if ',' in soc_data:
                values = [v.strip() for v in soc_data.split(',')]
                if len(values) >= 11:  # Extended format (11+ values)
                    # Parse numeric values safely
                    def safe_int(val):
                        try:
                            return int(val)
                        except ValueError:
                            return val

                    pack_voltage_mv = safe_int(values[3]) if len(values) > 3 else 0
                    voltage_max_mv = safe_int(values[8]) if len(values) > 8 else 0
                    voltage_min_1_mv = safe_int(values[9]) if len(values) > 9 else 0
                    voltage_min_2_mv = safe_int(values[10]) if len(values) > 10 else 0

                    # Build structured data dictionary directly
                    structured_data = {
                        'soc_raw_1': safe_int(values[0]) if len(values) > 0 else 0,
                        'soc_raw_2': safe_int(values[1]) if len(values) > 1 else 0,
                        'soc_raw_3': safe_int(values[2]) if len(values) > 2 else 0,
                        'pack_voltage_volts': round(pack_voltage_mv / 1000.0, 3) if isinstance(pack_voltage_mv, int) else pack_voltage_mv,
                        'pack_voltage_mv': pack_voltage_mv,  # Deprecated, use pack_voltage_volts
                        'soc_percent_1': safe_int(values[4]) if len(values) > 4 else 0,
                        'soc_percent_2': safe_int(values[5]) if len(values) > 5 else 0,
                        'soc_percent_3': safe_int(values[6]) if len(values) > 6 else 0,
                        'balance_count': safe_int(values[7]) if len(values) > 7 else 0,
                        'voltage_max_volts': round(voltage_max_mv / 1000.0, 3) if isinstance(voltage_max_mv, int) else voltage_max_mv,
                        'voltage_min_1_volts': round(voltage_min_1_mv / 1000.0, 3) if isinstance(voltage_min_1_mv, int) else voltage_min_1_mv,
                        'voltage_min_2_volts': round(voltage_min_2_mv / 1000.0, 3) if isinstance(voltage_min_2_mv, int) else voltage_min_2_mv,
                        'voltage_max': voltage_max_mv,  # Deprecated, use voltage_max_volts
                        'voltage_min_1': voltage_min_1_mv,  # Deprecated, use voltage_min_1_volts
                        'voltage_min_2': voltage_min_2_mv,  # Deprecated, use voltage_min_2_volts
                        'current_ma': safe_int(values[11]) if len(values) > 11 else None,
                        'current_amps': round(safe_int(values[11]) / 1000.0, 3) if len(values) > 11 and isinstance(safe_int(values[11]), int) else None
                    }

                    # Generate legacy conditions string for backward compatibility
                    legacy_conditions = message  # Keep original debug message

                    return {
                        'event': 'SOC Data',
                        'log_level': log_level,
                        'structured_data': structured_data,  # NEW: Direct structured data
                        'conditions': legacy_conditions  # LEGACY: For backward compatibility
                    }
                elif len(values) == 8:  # Compact format (8 values)
                    # Handle compact format similarly
                    def safe_int(val):
                        try:
                            return int(val)
                        except ValueError:
                            return val

                    pack_voltage_mv = safe_int(values[3])
                    structured_data = {
                        'soc_raw_1': safe_int(values[0]),
                        'soc_raw_2': safe_int(values[1]),
                        'soc_raw_3': safe_int(values[2]),
                        'pack_voltage_mv': pack_voltage_mv,
                        'pack_voltage_volts': pack_voltage_mv / 1000.0 if isinstance(pack_voltage_mv, int) else pack_voltage_mv,
                        'soc_percent_1': safe_int(values[4]),
                        'soc_percent_2': safe_int(values[5]),
                        'soc_percent_3': safe_int(values[6]),
                        'balance_or_current': safe_int(values[7])  # Could be balance count or current
                    }

                    return {
                        'event': 'SOC Data',
                        'log_level': log_level,
                        'structured_data': structured_data,  # NEW: Direct structured data
                        'conditions': message  # LEGACY: For backward compatibility
                    }

        if message.startswith('DEBUG:'):
            message = message[7:].strip()
            log_level = 'DEBUG'
        elif message.startswith('INFO:'):
            message = message[6:].strip()
            log_level = 'INFO'
        elif message.startswith('ERROR:'):
            message = message[7:].strip()
            log_level = 'ERROR'
        elif message.startswith('WARNING:'):
            message = message[9:].strip()
            log_level = 'WARNING'

        # Check if this is a charger debug message and optimize it directly
        if message.startswith('Charger ') and 'SN:' in message and 'SW:' in message:
            import re

            # Pattern to match various charger message formats:
            # "Charger 6 Stopped SN:2329104 SW:209 236Vac  50Hz EVSE  8A"
            # "Charger 6 Charging SN:2329104 SW:209 237Vac 50Hz EVSE 16A"
            # "Charger 6 Charging SN:2329104 SW:209 237Vac  50Hz EVSE 16A" (extra spaces)
            charger_pattern = r'Charger\s+(\d+)\s+(\w+)\s+SN:(\d+)\s+SW:(\d+)\s+(\d+)Vac\s+(\d+)Hz\s+EVSE\s+(\d+)A'
            match = re.search(charger_pattern, message)

            if match:
                charger_num, status, serial_num, sw_version, voltage_ac, frequency, evse_current = match.groups()

                # Build structured data dictionary
                structured_data = {
                    'charger_number': int(charger_num),
                    'status': status,
                    'serial_number': serial_num,
                    'software_version': int(sw_version),
                    'voltage_ac': int(voltage_ac),
                    'frequency_hz': int(frequency),
                    'evse_current_amps': int(evse_current)
                }

                return {
                    'event': 'Charger Status',
                    'log_level': log_level,
                    'structured_data': structured_data,  # NEW: Direct structured data
                    'conditions': message  # LEGACY: For backward compatibility
                }
            else:
                # If pattern doesn't match exactly, still try to extract some basic charger info
                basic_charger_pattern = r'Charger (\d+) (\w+)'
                basic_match = re.search(basic_charger_pattern, message)
                if basic_match:
                    charger_num, status = basic_match.groups()
                    return {
                        'event': 'Charger Status',
                        'log_level': log_level,
                        'structured_data': {
                            'charger_number': int(charger_num),
                            'status': status,
                            'raw_message': message  # Include full message for unknown formats
                        },
                        'conditions': message
                    }

        # For other debug messages, return as normal
        return {
            'event': message,
            'log_level': cls.fault_state_log_level(message) or log_level
        }

    # Gen3 fault text, "Fault set|pending|cleared: NAME": the level follows
    # the fault state, not the FAULT keyword in determine_log_level(), which
    # would make all three ERROR. A fault that is set is active; a pending one
    # will set unless it clears in time; a cleared one has ended. "Fault set &
    # cleared since last time faults logged" is not a fault state and is left
    # alone.
    FAULT_STATE_LOG_LEVELS = {'set': 'ERROR', 'pending': 'WARNING', 'cleared': 'INFO'}
    _FAULT_STATE_TEXT = re.compile(r'Fault (set|pending|cleared): ')

    @classmethod
    def fault_state_log_level(cls, message):
        """ERROR, WARNING or INFO for Gen3 fault state text, else None."""
        m = cls._FAULT_STATE_TEXT.match(message or '')
        return cls.FAULT_STATE_LOG_LEVELS.get(m.group(1)) if m else None

    @classmethod
    def board_status(cls, x):
        causes = {
            0x04: 'Software',
        }

        return {
            'event': 'BMS Reset',
            'conditions': causes.get(BinaryTools.unpack('uint8', x, 0x00),
                                     'Unknown')
        }

    @classmethod
    def key_state(cls, x):
        # Extract binary data once
        key_on = BinaryTools.unpack('bool', x, 0x0)
        key_state_text = convert_bit_to_on_off(key_on)

        # Build structured data
        structured_data = {
            'key_on': key_on,
            'key_state': key_state_text,
            'is_key_on': key_on,
            'is_key_off': not key_on
        }

        # Generate legacy event string for backward compatibility
        event_name = 'Key ' + key_state_text + (' ' if key_on else '')

        return {
            'event': event_name,
            'structured_data': structured_data
        }

    @classmethod
    def battery_can_link_up(cls, x):
        return {
            'event': 'Module {module:02} CAN Link Up'.format(
                module=BinaryTools.unpack('uint8', x, 0x0)
            )
        }

    @classmethod
    def battery_can_link_down(cls, x):
        return {
            'event': 'Module {module:02} CAN Link Down'.format(
                module=BinaryTools.unpack('uint8', x, 0x0)
            )
        }

    @classmethod
    def sevcon_can_link_up(cls, _):
        return {
            'event': 'Sevcon CAN Link Up'
        }

    @classmethod
    def sevcon_can_link_down(cls, x):
        return {
            'event': 'Sevcon CAN Link Down'
        }

    @classmethod
    def run_status(cls, x):
        mod_translate = {
            0x00: '00',
            0x01: '10',
            0x02: '01',
            0x03: '11',
        }

        # Extract raw binary data once into structured format
        pack_temp_hi = BinaryTools.unpack('uint8', x, 0x0)
        pack_temp_low = BinaryTools.unpack('uint8', x, 0x1)
        soc = BinaryTools.unpack('uint16', x, 0x2)
        pack_voltage = convert_mv_to_v(BinaryTools.unpack('uint32', x, 0x4))
        motor_temp = BinaryTools.unpack('int16', x, 0x8)
        controller_temp = BinaryTools.unpack('int16', x, 0xa)
        rpm = BinaryTools.unpack('uint16', x, 0xc)
        battery_current = BinaryTools.unpack('int16', x, 0x10)
        mods_raw = BinaryTools.unpack('uint8', x, 0x12)
        mods = mod_translate.get(mods_raw, 'Unknown')
        motor_current = BinaryTools.unpack('int16', x, 0x13)
        ambient_temp = BinaryTools.unpack('int16', x, 0x15)
        odometer = BinaryTools.unpack('uint32', x, 0x17)

        # Build structured data dictionary
        structured_data = {
            'pack_temp_high_celsius': pack_temp_hi,
            'pack_temp_low_celsius': pack_temp_low,
            'state_of_charge_percent': soc,
            'pack_voltage_volts': pack_voltage,
            'motor_temp_celsius': motor_temp,
            'controller_temp_celsius': controller_temp,
            'motor_rpm': rpm,
            'battery_current_amps': battery_current,
            'motor_current_amps': motor_current,
            'ambient_temp_celsius': ambient_temp,
            'odometer_km': odometer,
            'mods': mods,
            'mods_raw': mods_raw
        }

        # Generate legacy conditions string for backward compatibility
        legacy_conditions = (
            'PackTemp: h {pack_temp_hi}C, l {pack_temp_low}C, '
            'PackSOC:{soc:3d}%, '
            'Vpack:{pack_voltage:7.3f}V, '
            'MotAmps:{motor_current:4d}, BattAmps:{battery_current:4d}, '
            'Mods: {mods}, '
            'MotTemp:{motor_temp:4d}C, CtrlTemp:{controller_temp:4d}C, '
            'AmbTemp:{ambient_temp:4d}C, '
            'MotRPM:{rpm:4d}, '
            'Odo:{odometer:5d}km').format(
                pack_temp_hi=pack_temp_hi,
                pack_temp_low=pack_temp_low,
                soc=soc,
                pack_voltage=pack_voltage,
                motor_temp=motor_temp,
                controller_temp=controller_temp,
                rpm=rpm,
                battery_current=battery_current,
                mods=mods,
                motor_current=motor_current,
                ambient_temp=ambient_temp,
                odometer=odometer)

        return {
            'event': 'Riding',
            'structured_data': structured_data,  # NEW: Direct structured data
            'conditions': legacy_conditions  # LEGACY: For backward compatibility
        }

    @classmethod
    def charging_status(cls, x):
        # Extract raw binary data once into structured format
        pack_temp_hi = BinaryTools.unpack('uint8', x, 0x00)
        pack_temp_low = BinaryTools.unpack('uint8', x, 0x01)
        soc = BinaryTools.unpack('uint16', x, 0x02)
        pack_voltage = convert_mv_to_v(BinaryTools.unpack('uint32', x, 0x4))
        battery_current = BinaryTools.unpack('int8', x, 0x08)
        mods = BinaryTools.unpack('uint8', x, 0x0c)
        ambient_temp = BinaryTools.unpack('int8', x, 0x0d)

        # Build structured data dictionary
        structured_data = {
            'pack_temp_high_celsius': pack_temp_hi,
            'pack_temp_low_celsius': pack_temp_low,
            'ambient_temp_celsius': ambient_temp,
            'state_of_charge_percent': soc,
            'pack_voltage_volts': pack_voltage,
            'battery_current_amps': battery_current,
            'mods': mods,
            'mbb_charge_enabled': True,  # Always true based on message format
            'bms_charge_enabled': False  # Always false based on message format
        }

        # Generate legacy conditions string for backward compatibility
        legacy_conditions = (
            'PackTemp: h {pack_temp_hi}C, l {pack_temp_low}C, AmbTemp: {ambient_temp}C, '
            'PackSOC:{soc:3d}%, Vpack:{pack_voltage:7.3f}V, BattAmps: {battery_current:3d}, '
            'Mods: {mods:02b}, MbbChgEn: Yes, BmsChgEn: No').format(
                pack_temp_hi=pack_temp_hi,
                pack_temp_low=pack_temp_low,
                ambient_temp=ambient_temp,
                soc=soc,
                pack_voltage=pack_voltage,
                battery_current=battery_current,
                mods=mods)

        return {
            'event': 'Charging',
            'structured_data': structured_data,  # NEW: Direct structured data
            'conditions': legacy_conditions  # LEGACY: For backward compatibility
        }

    @classmethod
    def sevcon_status(cls, x):
        cause = {
            0x4681: 'Preop',
            0x4884: 'Sequence Fault',
            0x4981: 'Throttle Fault',
        }

        # Extract binary data once
        error_code = BinaryTools.unpack('uint16', x, 0x00)
        sevcon_code = BinaryTools.unpack('uint16', x, 0x02)
        error_reg = BinaryTools.unpack('uint8', x, 0x04)
        additional_data = x[5:] if len(x) > 5 else []

        # Build structured data
        structured_data = {
            'error_code': error_code,
            'error_code_hex': f'0x{error_code:04X}',
            'sevcon_error_code': sevcon_code,
            'sevcon_error_code_hex': f'0x{sevcon_code:04X}',
            'error_register': error_reg,
            'error_register_hex': f'0x{error_reg:02X}',
            'additional_data_hex': [f'{c:02X}' for c in additional_data],
            'additional_data_raw': list(additional_data),
            'cause': cause.get(sevcon_code, 'Unknown'),
            'is_known_error': sevcon_code in cause
        }

        # Generate legacy conditions string for backward compatibility
        legacy_conditions = ('Error Code: 0x{code:04X}, Error Reg: 0x{reg:02X}, '
                           'Sevcon Error Code: 0x{sevcon_code:04X}, Data: {data}, {cause}').format(
                              code=error_code,
                              reg=error_reg,
                              sevcon_code=sevcon_code,
                              data=' '.join([f'{c:02X}' for c in additional_data]),
                              cause=cause.get(sevcon_code, 'Unknown')
                          )

        return {
            'event': 'SEVCON CAN EMCY Frame',
            'structured_data': structured_data,
            'conditions': legacy_conditions
        }

    @classmethod
    def charger_status(cls, x):
        states = {
            0x00: 'Disconnected',
            0x01: 'Connected',
        }

        name = {
            0x00: 'Calex 720W',
            0x01: 'Calex 1200W',
            0x02: 'External Chg 0',
            0x03: 'External Chg 1',
        }

        # Extract binary data once
        charger_state_code = BinaryTools.unpack('uint8', x, 0x1)
        charger_id = BinaryTools.unpack('uint8', x, 0x0)
        state_name = states.get(charger_state_code, 'Unknown')
        charger_name = name.get(charger_id, 'Unknown')

        # Build structured data
        structured_data = {
            'charger_id': charger_id,
            'charger_name': charger_name,
            'state_code': charger_state_code,
            'state': state_name,
            'is_connected': charger_state_code == 0x01,
            'is_calex_720w': charger_id == 0x00,
            'is_calex_1200w': charger_id == 0x01,
            'is_external_charger': charger_id in [0x02, 0x03],
            'is_known_charger': charger_id in name
        }

        # Generate legacy event string for backward compatibility
        event_name = '{name} Charger {charger_id} {state:13s}'.format(
            charger_id=charger_id,
            state=state_name,
            name=charger_name
        )

        return {
            'event': event_name,
            'structured_data': structured_data
        }

    @classmethod
    def firmware_build_info(cls, x):
        """Type 0x32: firmware build-info string. Shape confirmed against
        real corpus samples in analysis/type_0x32.md and
        analysis/type_0x32_decode.md: one leading byte of unidentified
        meaning (doesn't block decode and doesn't correlate cleanly with
        anything else checked - captured as opaque data, not interpreted),
        a C-style build date/time string ("Aug  9 2019 14:22:32\\0"), and,
        when anything follows that string's null terminator, one or more
        further null-terminated ASCII fields - a build number and a flash
        bank identifier ("banka"/"bankb") on every real sample seen at
        22, 31, 32, and 38 bytes. The 38-byte form was confirmed directly,
        not assumed from the shorter forms: real samples carry the same
        two fields, just a longer (9-character, hex-shaped) build
        identifier in the first one instead of a 2-3 digit number.

        Anything that doesn't fit this shape - the date string failing to
        parse, or the remainder not being clean null-terminated ASCII -
        falls back to the same raw-hex report unhandled_entry_format()
        already gives this type today, rather than guessing at field
        names for structure that was never verified. One real corpus
        occurrence (in a raw firmware-image file misidentified as a log
        by filename, not a genuine log entry) hits exactly this path.
        """
        null_idx = x.find(b'\x00', 0x1)
        if len(x) < 2 or null_idx == -1:
            return cls.unhandled_entry_format(0x32, x)

        leading_byte = BinaryTools.unpack('uint8', x, 0x0)
        try:
            date_str = x[0x1:null_idx].decode('ascii')
        except UnicodeDecodeError:
            return cls.unhandled_entry_format(0x32, x)

        try:
            build_time = datetime.strptime(date_str, '%b %d %Y %H:%M:%S')
        except ValueError:
            return cls.unhandled_entry_format(0x32, x)

        structured_data = {
            'leading_byte': leading_byte,
            'build_date': build_time.strftime(ZERO_TIME_FORMAT),
        }

        # Bytes after the date string's own null terminator - confirmed
        # empty on the 22-byte form, and a build number + flash bank on
        # every longer form seen.
        suffix = x[null_idx + 1:]
        if suffix:
            parts = suffix.split(b'\x00')
            # A clean run of null-terminated ASCII fields splits into N
            # field strings plus one trailing empty part (the byte past
            # the last field's own terminator). Anything else - a
            # dangling unterminated tail, or a field that isn't printable
            # ASCII - is structure this report never confirmed; reported
            # as raw hex instead of naming fields that were never seen.
            clean = len(parts) > 1 and parts[-1] == b''
            field_strs = []
            if clean:
                for part in parts[:-1]:
                    try:
                        field_str = part.decode('ascii')
                    except UnicodeDecodeError:
                        clean = False
                        break
                    if not all(32 <= ord(c) < 127 for c in field_str):
                        clean = False
                        break
                    field_strs.append(field_str)

            if clean and field_strs:
                # Confirmed on the 22/31/32/38-byte forms alike: first
                # extra field is a build number (plain digits on the
                # shorter forms, a longer hex-shaped identifier on the
                # 38-byte form - kept as a string either way it doesn't
                # parse as a plain integer), second is the flash bank.
                # Any further fields are outside what's been confirmed
                # for this type - kept, not dropped, under a generic name.
                build_number = field_strs[0]
                structured_data['build_number'] = (
                    int(build_number) if build_number.isdigit() else build_number
                )
                if len(field_strs) >= 2:
                    structured_data['flash_bank'] = field_strs[1]
                if len(field_strs) > 2:
                    structured_data['build_info_extra_fields'] = field_strs[2:]
            else:
                structured_data['build_info_suffix_raw_hex'] = display_bytes_hex(suffix)

        conditions = f"Built {structured_data['build_date']}"
        if 'build_number' in structured_data:
            conditions += f", build {structured_data['build_number']}"
        if 'flash_bank' in structured_data:
            conditions += f", {structured_data['flash_bank']}"

        return {
            'event': 'Firmware Build Info',
            'conditions': conditions,
            'structured_data': structured_data
        }

    # No entry of any type in the FST/Gen3 file set carries a sub-second value
    # above this (the maximum seen is exactly 1,000,000), so a decoder that
    # sees more is not looking at an FST entry. Two legacy BMS files hold a
    # 24-byte ASCII text entry of type 0x4F that passes every other check.
    FST_SUBSECOND_MAX_US = 1000000

    @classmethod
    def fst_entry_prefix(cls, x):
        """The 6-byte prefix at the start of every FST/Gen3 MBB entry payload
        that this parser decodes structurally (types 0x48, 0x4B-0x4D, 0x4F).
        Bytes 0-3 are a little-endian u32 in the range 0-1,000,000 that is
        almost always a multiple of 1000, and are read as the sub-second part
        of the entry's timestamp, in microseconds: sorted by the entry's own
        4-byte seconds field alone this value looks non-monotonic, but taken
        together with it (seconds * 1e6 + this value) it is monotonic in walk
        order except at the ring-buffer wrap point. It is NOT an odometer,
        despite matching odometer_m's scale. See analysis/fst_part1_decoders.md.

        Byte 4 is a per-entry sequence counter (mod 256): in the FST/Gen3
        file set it increases by exactly 1 between 97.3% of adjacent entries
        in walk order (804,148 of 826,535 pairs), for entries of every type,
        not only the ones decoded here. Byte 5 is the UTC offset in hours, a
        signed 8-bit value (mostly 0xf9, 0x02, 0xfc, 0xfb, 0x01, that is -7,
        +2, -4, -5 and +1). It is returned as read, unsigned, under the key
        'marker'.
        """
        return {
            'subsecond_us': BinaryTools.unpack('uint32', x, 0x0),
            'sequence': BinaryTools.unpack('uint8', x, 0x4),
            'marker': BinaryTools.unpack('uint8', x, 0x5),
        }

    # Entry type 0x48: charger table. A 6-byte prefix (see fst_entry_prefix)
    # followed by one 49-byte record per charger unit. Payloads are 55 bytes
    # (one charger) or 104 bytes (two: the second is the first's layout again,
    # not a different structure). Each record, offsets relative to its start:
    #   0-9   name, 10 bytes, ASCII, NUL padded (5 values seen, see below)
    #  10-11  flags, 2 bytes (first byte is 0x80 or 0x20 in 95.7% of records)
    #  12-28  17-byte measurement block, undecoded
    #  29     hertz (0, or 47-63 in all but 14 of 10,104 records)
    #  30     unidentified byte
    #  31     id (0x10, 0x11, 0x12)
    #  32-33  version, u16 LE
    #  34-37  serial number, u32 LE
    #  38-48  11-byte trailer, undecoded
    # Evidence and full-population validation: analysis/fst_part1_decoders.md.
    CHARGER_RECORD_OFFSET = 6
    CHARGER_RECORD_LEN = 49

    @classmethod
    def charger_info(cls, x):
        """Type 0x48 - charger table (55 or 104 bytes: one or two 49-byte
        charger records after the shared 6-byte prefix).

        The name, flags, hertz, id, version and serial number are decoded.
        The 17-byte measurement block, the single unidentified byte and the
        11-byte trailer are kept, undecoded, in each record's raw_hex.

        A payload whose length is not the prefix plus a whole number of
        records, or whose name field is not NUL-padded printable ASCII,
        falls back to the raw-hex report unhandled_entry_format() already
        gives this type.
        """
        record_bytes = len(x) - cls.CHARGER_RECORD_OFFSET
        if record_bytes < cls.CHARGER_RECORD_LEN or record_bytes % cls.CHARGER_RECORD_LEN:
            return cls.unhandled_entry_format(0x48, x)

        prefix = cls.fst_entry_prefix(x)
        if prefix['subsecond_us'] > cls.FST_SUBSECOND_MAX_US:
            return cls.unhandled_entry_format(0x48, x)

        chargers = []
        for index in range(record_bytes // cls.CHARGER_RECORD_LEN):
            start = cls.CHARGER_RECORD_OFFSET + index * cls.CHARGER_RECORD_LEN
            record = x[start:start + cls.CHARGER_RECORD_LEN]

            name_field = bytes(record[0:10])
            name_text = name_field.rstrip(b'\x00')
            if not name_text or not all(32 <= c < 127 for c in name_text):
                return cls.unhandled_entry_format(0x48, x)

            chargers.append({
                'name': name_text.decode('ascii').strip(),
                'flags': BinaryTools.unpack('uint16', record, 10),
                'hertz': BinaryTools.unpack('uint8', record, 29),
                'id': BinaryTools.unpack('uint8', record, 31),
                'version': BinaryTools.unpack('uint16', record, 32),
                'serial_number': BinaryTools.unpack('uint32', record, 34),
                'raw_hex': bytes(record).hex(),
            })

        structured_data = dict(prefix)
        structured_data['charger_count'] = len(chargers)
        structured_data['chargers'] = chargers

        conditions = '; '.join(
            f"{c['name']} id {c['id']}, serial {c['serial_number']}, "
            f"version {c['version']}, {c['hertz']} Hz"
            for c in chargers
        )

        return {
            'event': 'Charger Info',
            'conditions': conditions,
            'structured_data': structured_data
        }

    @classmethod
    def queue_full(cls, x):
        """Type 0x4F - FreeRTOS queue-full report (24 bytes): the shared
        6-byte prefix, a 10-byte NUL-padded ASCII queue name, then two
        little-endian u32 values.

        Eleven queue names occur in the FST/Gen3 file set (CAN1txQ, CAN2txQ,
        logQ, CAN1RxQ, CAN0RxQ, uarttxQ, dashQ, uartrxQ, pduQ, CAN2RxQ,
        lssQ); the name is not restricted to that list. The first u32 is a
        near-constant per queue name (8 for logQ, 6 for dashQ, 16 for CAN2txQ
        and so on, with a few exceptions), which reads like the queue's
        capacity; the second varies from 1 to 20,283 and is not monotonic.
        Neither is confirmed, so both are exposed under neutral names.
        See analysis/issue16_entry_types.md and analysis/fst_part1_decoders.md.

        Any payload that is not exactly 24 bytes, or whose name field is not
        NUL-padded printable ASCII, or whose sub-second value is above
        FST_SUBSECOND_MAX_US, falls back to the raw-hex report
        unhandled_entry_format() already gives this type.
        """
        if len(x) != 24:
            return cls.unhandled_entry_format(0x4f, x)

        name_text = bytes(x[6:16]).rstrip(b'\x00')
        if not name_text or not all(32 <= c < 127 for c in name_text):
            return cls.unhandled_entry_format(0x4f, x)
        queue_name = name_text.decode('ascii')

        prefix = cls.fst_entry_prefix(x)
        if prefix['subsecond_us'] > cls.FST_SUBSECOND_MAX_US:
            return cls.unhandled_entry_format(0x4f, x)

        structured_data = dict(prefix)
        structured_data['queue_name'] = queue_name
        structured_data['value_a'] = BinaryTools.unpack('uint32', x, 16)
        structured_data['value_b'] = BinaryTools.unpack('uint32', x, 20)

        return {
            'event': 'Queue Full',
            'conditions': (f"Queue {queue_name}: a={structured_data['value_a']}, "
                           f"b={structured_data['value_b']}"),
            'structured_data': structured_data
        }

    # Entry type 0x4E: FST/Gen3 firmware build info, the same role as the
    # classic MBB's already-decoded type 0x32 (Gen2.firmware_build_info):
    # a build date/time string followed by a flash bank identifier
    # ("banka"/"bankb", the same two literal values 0x32 and the MBB
    # firmware image strings use). Payloads are
    # 60 bytes (with a trailing build identifier after the bank field) or
    # 58 bytes (without it) - never confirmed to occur past those, so both
    # are gated exactly. Layout: the shared 6-byte prefix (see
    # fst_entry_prefix), the previous and the new firmware revision as u16
    # LE at 6-7 and 8-9 (the datasheet's firmware_updated record; equal
    # when the entry is not an update; Gen3TelemetryFirmware reads them),
    # then a NUL-terminated ASCII date string starting at offset
    # 10, in one of two formats seen (older C-style "Sep 20 2019
    # 16:26:26", newer "2021-11-08_134947"), then zero padding, then
    # "banka" or "bankb" (NUL-terminated), then - on the 60-byte form only
    # - a short hex-shaped build identifier (NUL-terminated). Confirmed at
    # full population scale: every one of 41 real MBB entries (37 of 60
    # bytes, 4 of 58) parses a date and finds a bank string; of 1,030 raw
    # entries of this type across all real logs checked (most of them
    # marker-corrupted noise in the 131,328-byte BMS page format, the same
    # class of artifact seen in
    # 0x4B-0x4D), exactly these same 41 pass every gate below and 0 others
    # do - the gates are self-identifying, no log_type check needed.
    GEN3_BUILD_DATE_FORMATS = ('%b %d %Y %H:%M:%S', '%Y-%m-%d_%H%M%S')
    GEN3_BUILD_BANK_RE = re.compile(rb'bank[ab]\x00')

    @classmethod
    def gen3_firmware_build_info(cls, x):
        if len(x) not in (58, 60):
            return cls.unhandled_entry_format(0x4e, x)

        prefix = cls.fst_entry_prefix(x)
        if prefix['subsecond_us'] > cls.FST_SUBSECOND_MAX_US:
            return cls.unhandled_entry_format(0x4e, x)

        date_end = x.find(b'\x00', 10)
        if date_end == -1 or date_end == 10:
            return cls.unhandled_entry_format(0x4e, x)
        try:
            date_str = bytes(x[10:date_end]).decode('ascii')
        except UnicodeDecodeError:
            return cls.unhandled_entry_format(0x4e, x)

        build_time = None
        for fmt in cls.GEN3_BUILD_DATE_FORMATS:
            try:
                build_time = datetime.strptime(date_str, fmt)
                break
            except ValueError:
                continue
        if build_time is None:
            return cls.unhandled_entry_format(0x4e, x)

        match = cls.GEN3_BUILD_BANK_RE.search(bytes(x[date_end:]))
        if not match:
            return cls.unhandled_entry_format(0x4e, x)
        bank_start = date_end + match.start()
        flash_bank = bytes(x[bank_start:bank_start + 5]).decode('ascii')

        structured_data = dict(prefix)
        structured_data['build_date'] = build_time.strftime(ZERO_TIME_FORMAT)
        structured_data['flash_bank'] = flash_bank
        after_bank = bytes(x[bank_start + 6:])
        build_id_raw = after_bank.split(b'\x00')[0]
        if build_id_raw and all(32 <= c < 127 for c in build_id_raw):
            structured_data['build_id'] = build_id_raw.decode('ascii')
        structured_data['raw_hex'] = bytes(x).hex()

        conditions = f"Built {structured_data['build_date']}, {flash_bank}"
        if 'build_id' in structured_data:
            conditions += f", {structured_data['build_id']}"

        return {
            'event': 'Firmware Build Info',
            'conditions': conditions,
            'structured_data': structured_data
        }

    # Entry types 0x4B/0x4C/0x4D: one record family, three sizes. A telemetry
    # sub-block widens by exactly 4 bytes per tier, and a 4-byte null-padded
    # ASCII state tag sits at a fixed offset relative to the end of that
    # block. Layout and evidence: analysis/atomicdog_family_decode.md;
    # full-population confirmation: analysis/fst_part1_decoders.md.
    # message_type -> (tier name, exact payload length, state tag offset)
    STATE_SNAPSHOT_TIERS = {
        0x4b: ('small', 46, 35),
        0x4c: ('medium', 77, 39),
        0x4d: ('large', 89, 43),
    }
    STATE_SNAPSHOT_TAGS = frozenset(
        ['RUN', 'PWSU', 'CHRG', 'WAIT', 'STOP', 'HIB', 'WAKE', 'FWUP', 'STRT'])

    @classmethod
    def state_snapshot(cls, message_type, x):
        """Types 0x4B/0x4C/0x4D - state-tagged snapshot (46/77/89 bytes).

        Decodes only what was confirmed: the tier (implied by the type), the
        state tag, and the shared 6-byte prefix. Every other byte is
        unidentified and is kept as-is in raw_hex rather than guessed at.
        Anything that is not exactly the expected length, or whose tag is
        not one of the nine known values, falls back to the raw-hex report
        unhandled_entry_format() already gives these types.
        """
        tier, length, tag_offset = cls.STATE_SNAPSHOT_TIERS[message_type]
        if len(x) != length:
            return cls.unhandled_entry_format(message_type, x)

        tag_bytes = bytes(x[tag_offset:tag_offset + 4])
        state = tag_bytes.rstrip(b'\x00').decode('ascii', errors='replace')
        if state not in cls.STATE_SNAPSHOT_TAGS or tag_bytes != state.encode('ascii').ljust(4, b'\x00'):
            return cls.unhandled_entry_format(message_type, x)

        prefix = cls.fst_entry_prefix(x)
        if prefix['subsecond_us'] > cls.FST_SUBSECOND_MAX_US:
            return cls.unhandled_entry_format(message_type, x)

        structured_data = {
            'snapshot_tier': tier,
            'state': state,
        }
        structured_data.update(prefix)
        structured_data['raw_hex'] = bytes(x).hex()

        return {
            'event': 'State Snapshot',
            'conditions': f'State: {state}, tier: {tier}',
            'structured_data': structured_data
        }

    # Entry types 0x4B/0x4C/0x4D, BMS side: a second, unrelated record family
    # that shares these three type codes with the MBB-side "State Snapshot"
    # family above but is a different layout entirely (different lengths,
    # no state tag, no ASCII vocabulary anywhere - confirmed in
    # analysis/bms_fst_type_family_recheck.md). This layout was reversed
    # from an external, unverified lead (zerologs.bike) and confirmed at
    # full population scale before being implemented here - see
    # analysis/bms_fst_offset_shift_test.md for the full derivation and
    # every plausibility check.
    #
    # One cell-telemetry field block, following the shared 6-byte FST
    # prefix (fst_entry_prefix) and one further, still-unidentified byte,
    # whose start shifts by exactly 4 bytes per tier:
    #   +0   u16 LE  low cell voltage, mV
    #   +2   u16 LE  unloaded (open-circuit) low cell voltage, mV - only
    #                populated while the pack is at rest; reads 0 otherwise
    #   +4   u16 LE  high cell voltage, mV
    #   +6   u8      state of charge, 0-100%
    #   +7   i32 LE  battery current, mA (negative = charging)
    #  +25   u24 LE  pack voltage, mV
    #
    # A byte at +30 was previously read as BMS temperature; dropped
    # 2026-09-24 (analysis/bms_fst_offset_shift_test.md correction section)
    # - the external source that suggested it retracted the reading and no
    # independent confirmation could be found in this file set. The byte
    # stays in raw_hex, undecoded.
    # message_type -> (block shift, valid payload lengths for this tier)
    BMS_CELL_TELEMETRY_TIERS = {
        0x4b: (0, (43, 45)),
        0x4c: (4, (61, 63)),
        0x4d: (8, (69, 71)),
    }
    BMS_CELL_TELEMETRY_FIELD_BASE = 14  # x-offset of the block's first byte for 0x4B

    @classmethod
    def bms_cell_telemetry(cls, message_type, x):
        """Types 0x4B/0x4C/0x4D, BMS side - cell telemetry snapshot.

        Decodes low/unloaded-low/high cell voltage, state of charge,
        battery current and pack voltage, plus the shared 6-byte prefix.
        Every other byte, including the one previously read as a BMS
        temperature (see analysis/bms_fst_offset_shift_test.md's
        2026-09-24 correction), is unidentified and is kept as-is in
        raw_hex rather than guessed at. A payload whose length is not one
        of the two confirmed lengths for its tier, or whose sub-second
        prefix value is out of range, falls back to the raw-hex report
        unhandled_entry_format() already gives these types.
        """
        shift, valid_lengths = cls.BMS_CELL_TELEMETRY_TIERS[message_type]
        if len(x) not in valid_lengths:
            return cls.unhandled_entry_format(message_type, x)

        prefix = cls.fst_entry_prefix(x)
        if prefix['subsecond_us'] > cls.FST_SUBSECOND_MAX_US:
            return cls.unhandled_entry_format(message_type, x)

        base = cls.BMS_CELL_TELEMETRY_FIELD_BASE + shift
        voltage_low = BinaryTools.unpack('uint16', x, base + 0)
        voltage_unloaded = BinaryTools.unpack('uint16', x, base + 2)
        voltage_high = BinaryTools.unpack('uint16', x, base + 4)
        soc = BinaryTools.unpack('uint8', x, base + 6)
        current_ma = BinaryTools.unpack('int32', x, base + 7)
        pack_voltage_mv = int.from_bytes(bytes(x[base + 25:base + 28]), 'little')

        structured_data = dict(prefix)
        structured_data.update({
            'voltage_low_cell_volts': voltage_low / 1000.0,
            'voltage_unloaded_cell_volts': voltage_unloaded / 1000.0,
            'voltage_high_cell_volts': voltage_high / 1000.0,
            'state_of_charge_percent': soc,
            'battery_current_amps': current_ma / 1000.0,
            'pack_voltage_volts': pack_voltage_mv / 1000.0,
        })

        structured_data['raw_hex'] = bytes(x).hex()

        conditions = (
            f"SOC:{soc}%, Vlow:{voltage_low}mV, Vhigh:{voltage_high}mV, "
            f"Vpack:{structured_data['pack_voltage_volts']:.3f}V, "
            f"I:{structured_data['battery_current_amps']:.3f}A"
        )

        return {
            'event': 'BMS Cell Telemetry',
            'conditions': conditions,
            'structured_data': structured_data
        }

    @classmethod
    def state_snapshot_dispatch(cls, message_type, x):
        """Types 0x4B/0x4C/0x4D dispatch: try the MBB-side State Snapshot
        shape first (state_snapshot), then the BMS-side cell telemetry
        shape (bms_cell_telemetry). The two never overlap (state_snapshot's
        lengths are 46/77/89, bms_cell_telemetry's are 43/45, 61/63, 69/71 -
        confirmed disjoint in analysis/bms_fst_type_family_recheck.md), so
        this changes nothing for any entry that already decoded as a State
        Snapshot; it only adds a second real decode for the shapes that
        previously fell through both checks to the raw-hex fallback.
        """
        result = cls.state_snapshot(message_type, x)
        if result.get('event') == 'State Snapshot':
            return result
        return cls.bms_cell_telemetry(message_type, x)

    # Fields shared by the state-tagged telemetry family 0x51 / 0x52 / 0x53,
    # all addressed relative to the start of the 4-byte state tag. The block in
    # front of the tag is aligned from the tag, so it is at the same
    # tag-relative offsets in every length variant:
    #   tag-25  validity flag byte (see TELEMETRY_*_FLAG_MASK)
    #   tag-21  u24 LE, mV, 0.1 V steps - DC bus voltage
    #   tag-17  i32 LE, mA, 0.1 A steps - DC bus current
    #   tag-13  u16 LE - motor RPM
    #   tag+5   u8 - temp_flags, one "read failed" bit per temperature (see
    #       TELEMETRY_TEMP_FLAG_BITS); a temperature whose bit is set is None
    #   tag+9   i32 LE - ambient temperature. The unit depends on the MBB
    #       firmware that wrote the entry: C x 100 on rev 13-17 and 20+,
    #       plain C on rev 18-19 (see telemetry_ambient)
    #   tag+13/17/21/25  i32 LE (range of an i8), C - motor temperature,
    #       inverter temperature, pack warmest, pack coldest (signed 32-bit
    #       words, see telemetry_extended_fields; read as unsigned bytes, a
    #       negative temperature shows as 256 minus its magnitude). The
    #       motor and inverter names are
    #       the firmware's own (Motor_Temp, Inverter_Temp), from John
    #       Myers' (atomicdog) Gen3 log format datasheet. Both belong to
    #       the controller validity group (zero exactly when that flag is
    #       set).
    # The tail after the temperatures is present only in some variants; the
    # offsets below are tag-relative and the four bytes of the tail that the
    # short variants lack are the 12 V battery voltage and its pad, so every later
    # field sits 4 bytes earlier in them:
    #   +29 u24 LE, uV - battery_12v_volts, long variants only. The
    #       battery-side sense point of the Gen3 12 V system: with the DC-DC
    #       converter running it is the same node as the converter output,
    #       but it stays meaningful when the converter is off. It does not
    #       exist on legacy bikes or on the Gen3 short variants (firmware
    #       13-30). It equals the "Battery" value in the MBB's
    #       "Requesting/Stopping 12v charge" text (median difference 0, within
    #       50 mV in 98.3% of 21,643 joined entries, correlation 0.994), not
    #       that text's "DC-DC" value (about 0.29 V) or its "Combined" value
    #       (0.73 V lower); and it sits on the ADC lattice
    #       v = 5128 x k + 4864 uV (5.128 mV LSB, about 21 V full scale) in
    #       46,966 of 46,967 entries.
    #   +35/+31 u24 LE - cumulative distance counter, never decreases,
    #       advances only while RUN; distance_km = counter x 0.1 km (the unit
    #       is a decision, see TELEMETRY_DISTANCE_KM_PER_UNIT).
    #   +39/+35 s32 LE - speed in mm/h (the datasheet's speed_mm_hr);
    #       speed_kmh = value / 1e6. Every non-negative value is an exact
    #       multiple of 18,750 (0.01875 km/h). A negative value is not a
    #       speed and gives None.
    #   +43/+39 u16 LE - estimated range in km x 100; range_km = value /
    #       100, None when the value is 0xFFFF.
    # message_type, payload length -> {field: tag-relative offset}
    TELEMETRY_TAIL_FIELDS = {
        (0x51, 68): {'aux': 29},
        (0x52, 81): {'counter': 31, 'speed': 35, 'range': 39},
        (0x52, 85): {'aux': 29, 'counter': 35, 'speed': 39, 'range': 43},
        (0x53, 95): {'counter': 31, 'speed': 35, 'range': 39},
        (0x53, 99): {'aux': 29, 'counter': 35, 'speed': 39, 'range': 43},
    }
    # Validity flag byte: two bit groups, set when the group's fields read as
    # zero because the source is not reporting. Checked on 82,840 entries
    # from real FST/Gen3 logs: the controller group (mask 0x1E) is set
    # exactly when the DC bus voltage is zero (and then DC bus current, RPM,
    # speed and the motor/controller temperatures are all zero too); the BMS
    # group (mask 0xE0) is set only when the pack voltage and current are
    # zero. A held, non-zero DC bus voltage while charging is NOT flagged.
    TELEMETRY_CONTROLLER_FLAG_MASK = 0x1E
    TELEMETRY_BMS_FLAG_MASK = 0xE0
    # The status flag byte (tag-25) and temp_flags (tag+5) use one bit map on
    # MBB firmware rev 18 and later and the same map shifted up one bit on rev
    # 13-17. In the status byte, bits 1, 3 and 5 (0x2A) occur only in the rev
    # 18+ map and bits 2, 4 and 7 (0x94) only in the shifted one, so an entry
    # with a set status bit names its own map; checked on 96,610 entries
    # against the firmware revision of the file and of 0x4E updates, 7
    # exceptions, all shifted entries in rev 20-21 files.
    TELEMETRY_STATUS_REV18_ONLY_BITS = 0x2A
    TELEMETRY_STATUS_REV13_17_ONLY_BITS = 0x94
    # temp_flags, rev 18+ map: bit -> temperature whose read failed. On rev
    # 13-17 each bit sits one higher.
    TELEMETRY_TEMP_FLAG_BITS = (
        (1, 'ambient_temperature_c'),
        (2, 'motor_temp_c'),
        (3, 'inverter_temp_c'),
        (4, 'pack_temperature_warmest_c'),
        (5, 'pack_temperature_coldest_c'),
    )
    # Ambient: a raw value inside this range reads as a plausible temperature
    # both as plain C and as C x 100 (-0.4 to 0.6 C), so only the firmware
    # revision can settle it; a raw value outside it is C x 100 on every
    # firmware, since it is no plausible plain C reading.
    TELEMETRY_AMBIENT_PLAIN_RANGE = (-40, 60)
    TELEMETRY_AMBIENT_PLAIN_REVS = (18, 19)
    # A scaled ambient outside this range is withheld as implausible.
    TELEMETRY_AMBIENT_PLAUSIBLE_C = (-40.0, 80.0)
    TELEMETRY_RANGE_NOT_AVAILABLE = 0xFFFF
    # Speed is logged in mm/h in steps of 18,750 (0.01875 km/h).
    TELEMETRY_SPEED_STEP = 18750
    TELEMETRY_SPEED_MM_PER_KM = 1e6
    # Distance counter unit: 0.1 km. The data are consistent with it but do
    # not pin it down independently (fitted 0.096 km per unit from 0.0599 mi,
    # within the +-4% per-model spread).
    TELEMETRY_DISTANCE_KM_PER_UNIT = 0.1
    VEHICLE_STATE_TELEMETRY_LENGTHS = (64, 68)

    @classmethod
    def telemetry_pack_fields(cls, x, tag_offset):
        """SOC, pack voltage and battery current for types 0x51 / 0x52 / 0x53
        (u8 at tag-9, u32 LE mV at tag-8, i32 LE mA at tag-4). Pack voltage
        and battery current are None when the BMS validity group (flag byte at
        tag-25, mask TELEMETRY_BMS_FLAG_MASK) says the BMS is not reporting:
        in every such entry both read zero, so the zero is a marker, not a
        measurement (43,356 of 82,840 entries checked). SOC is
        not in the group and is always reported. Returns (soc, volts, amps,
        conditions fragment)."""
        soc = BinaryTools.unpack('uint8', x, tag_offset - 9)
        flags = BinaryTools.unpack('uint8', x, tag_offset - 25)
        if flags & cls.TELEMETRY_BMS_FLAG_MASK:
            volts = amps = None
        else:
            volts = BinaryTools.unpack('uint32', x, tag_offset - 8) / 1000.0
            amps = BinaryTools.unpack('int32', x, tag_offset - 4) / 1000.0
        v_text = 'n/a' if volts is None else f'{volts:.3f}'
        i_text = 'n/a' if amps is None else f'{amps:.3f}'
        return soc, volts, amps, f'SOC:{soc}%, Vpack:{v_text}V, I:{i_text}A'

    @classmethod
    def telemetry_temperature(cls, x, offset, limit, scale=1.0):
        """A temperature stored as a little-endian int32 whose real range is
        -limit .. limit-1 (before scaling); None when the word is outside it,
        which only happens in entries whose tail was erased or overwritten."""
        value = BinaryTools.unpack('int32', x, offset)
        if not -limit <= value < limit:
            return None
        return value / scale if scale != 1.0 else value

    @classmethod
    def telemetry_flag_map_is_shifted(cls, status_flags, entry_rev):
        """True when an entry's status and temp_flags bytes use the rev 13-17
        bit map (the rev 18+ map shifted up one bit). A set status bit that
        occurs in only one map decides; otherwise the firmware revision the
        entry was written under decides (rev 18+ map when it is unknown)."""
        rev18 = status_flags & cls.TELEMETRY_STATUS_REV18_ONLY_BITS
        rev13 = status_flags & cls.TELEMETRY_STATUS_REV13_17_ONLY_BITS
        if rev13 and not rev18:
            return True
        if rev18 and not rev13:
            return False
        return entry_rev is not None and 13 <= entry_rev <= 17

    @classmethod
    def telemetry_ambient(cls, raw, shifted_map, entry_rev, x100_seen_earlier):
        """Ambient temperature in C from the raw tag+9 word, or None.

        The unit depends on the MBB firmware that wrote the entry: C x 100 on
        rev 13-17 and 20+, plain C on rev 18-19. A file's header revision is
        the one at download time, so older entries in the same file can come
        from an earlier revision (entry_rev already accounts for 0x4E firmware
        updates in the file). The rule, per entry:
          - a raw value outside TELEMETRY_AMBIENT_PLAIN_RANGE is C x 100 on
            any firmware;
          - inside it, the rev 13-17 bit map or rev 13-17 means C x 100, and
            rev 18-19 means plain C;
          - inside it on rev 20+, C x 100 when the same file already holds an
            earlier C x 100 reading with no 0x4E downgrade to rev 18-19 in
            between; otherwise the entry may be an older rev 18-19 entry and
            the scale is not settled, so the value is withheld (None).
        A scaled value outside TELEMETRY_AMBIENT_PLAUSIBLE_C is withheld too.
        """
        if raw is None:
            return None
        low, high = cls.TELEMETRY_AMBIENT_PLAIN_RANGE
        if not low <= raw <= high:
            value = raw / 100.0
        elif shifted_map or (entry_rev is not None and 13 <= entry_rev <= 17):
            value = raw / 100.0
        elif entry_rev in cls.TELEMETRY_AMBIENT_PLAIN_REVS:
            value = float(raw)
        elif entry_rev is not None and entry_rev >= 20 and x100_seen_earlier:
            value = raw / 100.0
        else:
            return None
        low, high = cls.TELEMETRY_AMBIENT_PLAUSIBLE_C
        if not low <= value <= high:
            return None
        return value

    @classmethod
    def telemetry_extended_fields(cls, message_type, x, tag_offset, firmware=None, timestamp=None):
        """Decode the DC bus, RPM, temperature, validity and tail fields that
        types 0x51 / 0x52 / 0x53 share. Returns (structured_data updates,
        conditions fragment). Fields the controller group flags as not
        reporting are None rather than zero, and so is a temperature whose
        temp_flags bit is set.

        firmware is the file's Gen3TelemetryFirmware and timestamp the
        entry's raw timestamp; together they give the firmware revision the
        entry was written under. Without them that revision is unknown."""
        flags = BinaryTools.unpack('uint8', x, tag_offset - 25)
        controller_ok = not (flags & cls.TELEMETRY_CONTROLLER_FLAG_MASK)
        bms_ok = not (flags & cls.TELEMETRY_BMS_FLAG_MASK)

        def ctl(value):
            return value if controller_ok else None

        if firmware is not None and timestamp is not None:
            entry_rev = firmware.rev_at(timestamp)
            x100_seen_earlier = firmware.x100_seen_before(timestamp)
        else:
            entry_rev, x100_seen_earlier = None, False
        shifted_map = cls.telemetry_flag_map_is_shifted(flags, entry_rev)
        temp_flags = BinaryTools.unpack('uint8', x, tag_offset + 5)
        failed = {name for bit, name in cls.TELEMETRY_TEMP_FLAG_BITS
                  if temp_flags >> (bit + 1 if shifted_map else bit) & 1}

        def temperature(name, value):
            return None if name in failed else value

        dc_bus_mv = int.from_bytes(bytes(x[tag_offset - 21:tag_offset - 18]), 'little')
        dc_bus_ma = BinaryTools.unpack('int32', x, tag_offset - 17)
        rpm = BinaryTools.unpack('uint16', x, tag_offset - 13)
        # The five temperatures are signed 32-bit words (tag+9, +13, +17, +21,
        # +25), not narrower fields: whenever a temperature is negative the
        # three bytes above its low byte are 0xff (every negative reading
        # checked, with no counterexample that is not an erased or
        # overwritten entry tail). A word that is not a plausible sign
        # extension (an entry whose tail was erased to 0xff or overwritten by
        # text) is withheld as None.
        ambient_raw = cls.telemetry_temperature(x, tag_offset + 9, 32768)
        ambient = cls.telemetry_ambient(ambient_raw, shifted_map, entry_rev, x100_seen_earlier)
        motor_t = cls.telemetry_temperature(x, tag_offset + 13, 128)
        inverter_t = cls.telemetry_temperature(x, tag_offset + 17, 128)
        pack_warm_t = cls.telemetry_temperature(x, tag_offset + 21, 128)
        pack_cold_t = cls.telemetry_temperature(x, tag_offset + 25, 128)

        data = {
            'motor_controller_data_valid': controller_ok,
            'bms_data_valid': bms_ok,
            'temp_flags': temp_flags,
            'dc_bus_voltage_volts': ctl(dc_bus_mv / 1000.0),
            'dc_bus_current_amps': ctl(dc_bus_ma / 1000.0),
            'motor_rpm': ctl(rpm),
            'ambient_temperature_c': temperature('ambient_temperature_c', ambient),
            'motor_temp_c': ctl(temperature('motor_temp_c', motor_t)),
            'inverter_temp_c': ctl(temperature('inverter_temp_c', inverter_t)),
            'pack_temperature_warmest_c': temperature('pack_temperature_warmest_c', pack_warm_t),
            'pack_temperature_coldest_c': temperature('pack_temperature_coldest_c', pack_cold_t),
        }

        def fmt(value, spec=''):
            return 'n/a' if value is None else format(value, spec)

        conditions = (
            f"Vdc:{fmt(data['dc_bus_voltage_volts'], '.1f')}V, "
            f"Idc:{fmt(data['dc_bus_current_amps'], '.1f')}A, "
            f"RPM:{fmt(data['motor_rpm'])}, Tamb:{fmt(data['ambient_temperature_c'], '.2f')}C, "
            f"Tmotor:{fmt(data['motor_temp_c'])}C, "
            f"Tinverter:{fmt(data['inverter_temp_c'])}C, "
            f"Tpack:{fmt(data['pack_temperature_warmest_c'])}/{fmt(data['pack_temperature_coldest_c'])}C"
        )

        tail = cls.TELEMETRY_TAIL_FIELDS.get((message_type, len(x)), {})
        if 'aux' in tail:
            aux_uv = int.from_bytes(bytes(x[tag_offset + tail['aux']:tag_offset + tail['aux'] + 3]), 'little')
            data['battery_12v_volts'] = aux_uv / 1e6
            conditions += f", Vbat12:{aux_uv / 1e6:.2f}V"
        if 'counter' in tail:
            at = tag_offset + tail['counter']
            counter = int.from_bytes(bytes(x[at:at + 3]), 'little')
            data['distance_km'] = round(counter * cls.TELEMETRY_DISTANCE_KM_PER_UNIT, 1)
            conditions += f", Odo:{data['distance_km']:.1f}km"
        if 'speed' in tail:
            speed_mm_h = BinaryTools.unpack('int32', x, tag_offset + tail['speed'])
            speed = None if speed_mm_h < 0 else speed_mm_h / cls.TELEMETRY_SPEED_MM_PER_KM
            data['speed_kmh'] = ctl(speed)
            conditions += f", Speed:{fmt(data['speed_kmh'])}km/h"
        if 'range' in tail:
            range_raw = BinaryTools.unpack('uint16', x, tag_offset + tail['range'])
            data['range_km'] = None if range_raw == cls.TELEMETRY_RANGE_NOT_AVAILABLE else range_raw / 100.0
            conditions += f", Range:{fmt(data['range_km'])}km"
        conditions += f", Valid(ctrl/bms):{int(controller_ok)}/{int(bms_ok)}"
        return data, conditions

    # Entry types 0x52 and 0x53: the medium and large tiers of the family
    # whose small tier is 0x51 (vehicle_state_telemetry). Same head layout as
    # 0x51 and as 0x4B-0x4D: the shared 6-byte prefix, then a block that
    # widens by 4 bytes per tier, then a 21-byte segment, then the 4-byte
    # NUL-padded ASCII state tag, so the tag sits at payload offset 35 / 39 /
    # 43 for 0x51 / 0x52 / 0x53. Each tier also comes in a variant 4 bytes
    # longer (0x52: 81 and 85 bytes; 0x53: 95 and 99, plus a rare 93).
    # The fields are decoded by telemetry_pack_fields and
    # telemetry_extended_fields; the whole payload is also kept in raw_hex.
    # message_type -> (tier name, accepted payload lengths, state tag offset)
    TELEMETRY_TIERS = {
        0x52: ('medium', (81, 85), 39),
        0x53: ('large', (93, 95, 99), 43),
    }
    TELEMETRY_TAGS = frozenset(
        ['RUN', 'PWSU', 'CHRG', 'WAIT', 'STOP', 'HIB', 'WAKE', 'FWUP', 'STRT', 'REV', 'PARK'])

    @classmethod
    def vehicle_state_telemetry_tier(cls, message_type, x, firmware=None, timestamp=None):
        """Types 0x52 / 0x53 - state-tagged telemetry, medium / large tier.

        Decodes the tier, the state tag, the shared 6-byte prefix, the SOC /
        pack voltage / battery current triple 0x51 also carries (u8 at
        tag-9, u32 LE mV at tag-8, i32 LE mA at tag-4, see
        telemetry_pack_fields) and the fields of telemetry_extended_fields,
        all addressed relative to the tag so every length variant of both
        tiers reads the same way. A payload whose length is not one of the
        accepted variants, or whose tag is not one of the known state names,
        falls back to the raw-hex report unhandled_entry_format() already
        gives these types.
        """
        tier, lengths, tag_offset = cls.TELEMETRY_TIERS[message_type]
        if len(x) not in lengths:
            return cls.unhandled_entry_format(message_type, x)

        tag_bytes = bytes(x[tag_offset:tag_offset + 4])
        state = tag_bytes.rstrip(b'\x00').decode('ascii', errors='replace')
        if state not in cls.TELEMETRY_TAGS or tag_bytes != state.encode('ascii').ljust(4, b'\x00'):
            return cls.unhandled_entry_format(message_type, x)

        prefix = cls.fst_entry_prefix(x)
        if prefix['subsecond_us'] > cls.FST_SUBSECOND_MAX_US:
            return cls.unhandled_entry_format(message_type, x)

        soc, pack_volts, pack_amps, pack_conditions = cls.telemetry_pack_fields(x, tag_offset)

        structured_data = {
            'telemetry_tier': tier,
            'state': state,
        }
        structured_data.update(prefix)
        structured_data['state_of_charge_percent'] = soc
        structured_data['pack_voltage_volts'] = pack_volts
        structured_data['battery_current_amps'] = pack_amps
        extended, extended_conditions = cls.telemetry_extended_fields(message_type, x, tag_offset, firmware, timestamp)
        structured_data.update(extended)
        structured_data['raw_hex'] = bytes(x).hex()

        return {
            'event': 'Vehicle State Telemetry',
            'conditions': f'State: {state}, tier: {tier}, {pack_conditions}, {extended_conditions}',
            'structured_data': structured_data
        }

    @classmethod
    def battery_status(cls, x):
        opening_contactor = 'Opening Contractor'
        closing_contactor = 'Closing Contractor'
        registered = 'Registered'
        events = {
            0x00: opening_contactor,
            0x01: closing_contactor,
            0x02: registered,
        }

        # Extract binary data once
        event = BinaryTools.unpack('uint8', x, 0x0)
        module_num = BinaryTools.unpack('uint8', x, 0x1)
        mod_volt = convert_mv_to_v(BinaryTools.unpack('uint32', x, 0x2))
        sys_max = convert_mv_to_v(BinaryTools.unpack('uint32', x, 0x6))
        sys_min = convert_mv_to_v(BinaryTools.unpack('uint32', x, 0xa))
        capacitor_volt = convert_mv_to_v(BinaryTools.unpack('uint32', x, 0x0e))
        battery_current = BinaryTools.unpack('int16', x, 0x12)
        serial_no = BinaryTools.unpack_str(x, 0x14, count=len(x[0x14:]))

        # Ensure the serial is printable
        printable_serial_no = ''.join(c for c in serial_no
                                      if c not in string.printable)
        if not printable_serial_no:
            printable_serial_no = hex_of_value(serial_no)

        event_name = events.get(event, 'Unknown (0x{:02x})'.format(event))

        # Build structured data
        structured_data = {
            'module_number': module_num,
            'event_type': event_name,
            'event_code': event,
            'module_voltage_volts': mod_volt,
            'system_max_voltage_volts': sys_max,
            'system_min_voltage_volts': sys_min,
            'voltage_difference_volts': sys_max - sys_min,
            'capacitor_voltage_volts': capacitor_volt,
            'battery_current_amps': battery_current,
            'serial_number': printable_serial_no,
            'precharge_percent': convert_ratio_to_percent(capacitor_volt, mod_volt) if event == 1 else None
        }

        # Generate legacy conditions string for backward compatibility
        if event_name == opening_contactor:
            conditions_msg = 'vmod: {modvolt:7.3f}V, batt curr: {batcurr:3.0f}A'.format(
                modvolt=mod_volt,
                batcurr=battery_current
            )
        elif event_name == closing_contactor:
            conditions_msg = ('vmod: {modvolt:7.3f}V, maxsys: {sysmax:7.3f}V, '
                              'minsys: {sysmin:7.3f}V, diff: {diff:0.03f}V, vcap: {vcap:6.3f}V, '
                              'prechg: {prechg:2.0f}%').format(
                modvolt=mod_volt,
                sysmax=sys_max,
                sysmin=sys_min,
                vcap=capacitor_volt,
                batcurr=battery_current,
                serial=printable_serial_no,
                diff=sys_max - sys_min,
                prechg=convert_ratio_to_percent(capacitor_volt, mod_volt))
        elif event_name == registered:
            conditions_msg = 'serial: {serial},  vmod: {modvolt:3.3f}V'.format(
                serial=printable_serial_no,
                modvolt=mod_volt
            )
        else:
            conditions_msg = ''

        return {
            'event': 'Module {module:02} {event}'.format(
                module=module_num,
                event=event_name
            ),
            'structured_data': structured_data,
            'conditions': conditions_msg
        }

    @classmethod
    def power_state(cls, x):
        sources = {
            0x01: 'Key Switch',
            0x02: 'Ext Charger 0',
            0x03: 'Ext Charger 1',
            0x04: 'Onboard Charger',
        }

        # Extract binary data once
        power_on_cause_code = BinaryTools.unpack('uint8', x, 0x1)
        power_on = BinaryTools.unpack('bool', x, 0x0)
        power_state_text = convert_bit_to_on_off(power_on)
        source_name = sources.get(power_on_cause_code, 'Unknown')

        # Build structured data
        structured_data = {
            'power_on': power_on,
            'power_state': power_state_text,
            'power_source_code': power_on_cause_code,
            'power_source': source_name,
            'is_key_switch': power_on_cause_code == 0x01,
            'is_external_charger': power_on_cause_code in [0x02, 0x03],
            'is_onboard_charger': power_on_cause_code == 0x04,
            'is_known_source': power_on_cause_code in sources
        }

        # Generate legacy conditions string for backward compatibility
        legacy_conditions = source_name

        return {
            'event': 'Power ' + power_state_text,
            'structured_data': structured_data,
            'conditions': legacy_conditions
        }

    @classmethod
    def sevcon_power_state(cls, x):
        # Extract binary data once
        power_on = BinaryTools.unpack('bool', x, 0x0)
        power_state_text = convert_bit_to_on_off(power_on)

        # Build structured data
        structured_data = {
            'sevcon_power_on': power_on,
            'power_state': power_state_text,
            'is_powered': power_on,
            'controller_type': 'sevcon'
        }

        return {
            'event': 'Sevcon Turned ' + power_state_text,
            'structured_data': structured_data,
            'conditions': None  # No legacy conditions needed for this simple event
        }

    @classmethod
    def show_bluetooth_state(cls, x):
        return {
            'event': 'BT RX buffer reset'
        }

    @classmethod
    def battery_discharge_current_limited(cls, x):
        # Extract binary data once
        limit = BinaryTools.unpack('uint16', x, 0x00)
        min_cell_mv = BinaryTools.unpack('uint16', x, 0x02)
        temp = BinaryTools.unpack('uint8', x, 0x04)
        max_amp = BinaryTools.unpack('uint16', x, 0x05)

        # Build structured data
        structured_data = {
            'limit_current_amps': limit,
            'max_current_amps': max_amp,
            'limit_percentage': convert_ratio_to_percent(limit, max_amp),
            'min_cell_voltage_mv': min_cell_mv,
            'min_cell_voltage_volts': round(min_cell_mv / 1000.0, 3),
            'max_pack_temp_celsius': temp,
            'is_current_limited': True,
            'current_reduction_amps': max_amp - limit
        }

        # Generate legacy conditions string for backward compatibility
        legacy_conditions = '{limit} A ({percent:.2f}%), MinCell: {min_cell}mV, MaxPackTemp: {temp}C'.format(
            limit=limit,
            min_cell=min_cell_mv,
            temp=temp,
            max_amp=max_amp,
            percent=convert_ratio_to_percent(limit, max_amp)
        )

        return {
            'event': 'Batt Dischg Cur Limited',
            'structured_data': structured_data,
            'conditions': legacy_conditions
        }

    @classmethod
    def low_chassis_isolation(cls, x):
        # Extract binary data once
        resistance_kohms = BinaryTools.unpack('uint32', x, 0x00)
        cell_number = BinaryTools.unpack('uint8', x, 0x04)

        # Build structured data
        structured_data = {
            'resistance_kohms': resistance_kohms,
            'resistance_ohms': resistance_kohms * 1000,
            'resistance_mohms': resistance_kohms * 1000000,
            'affected_cell_number': cell_number,
            'isolation_fault': True,
            'is_critical': resistance_kohms < 500  # Typical critical threshold
        }

        # Generate legacy conditions string for backward compatibility
        legacy_conditions = '{kohms} KOhms to cell {cell}'.format(
            kohms=resistance_kohms,
            cell=cell_number
        )

        return {
            'event': 'Low Chassis Isolation',
            'structured_data': structured_data,
            'conditions': legacy_conditions
        }

    @classmethod
    def precharge_decay_too_steep(cls, x):
        return {
            'event': 'Precharge Decay Too Steep. Restarting Sevcon.'
        }

    @classmethod
    def disarmed_status(cls, x):
        # Extract raw binary data once into structured format
        pack_temp_hi = BinaryTools.unpack('uint8', x, 0x0)
        pack_temp_low = BinaryTools.unpack('uint8', x, 0x1)
        soc = BinaryTools.unpack('uint16', x, 0x2)
        pack_voltage = convert_mv_to_v(BinaryTools.unpack('uint32', x, 0x4))
        motor_temp = BinaryTools.unpack('int16', x, 0x8)
        controller_temp = BinaryTools.unpack('int16', x, 0xa)
        rpm = BinaryTools.unpack('uint16', x, 0xc)
        battery_current = BinaryTools.unpack('uint8', x, 0x10)
        mods = BinaryTools.unpack('uint8', x, 0x12)
        motor_current = BinaryTools.unpack('int8', x, 0x13)
        ambient_temp = BinaryTools.unpack('int16', x, 0x15)
        odometer = BinaryTools.unpack('uint32', x, 0x17)

        # Build structured data dictionary
        structured_data = {
            'pack_temp_high_celsius': pack_temp_hi,
            'pack_temp_low_celsius': pack_temp_low,
            'state_of_charge_percent': soc,
            'pack_voltage_volts': pack_voltage,
            'motor_temp_celsius': motor_temp,
            'controller_temp_celsius': controller_temp,
            'motor_rpm': rpm,
            'battery_current_amps': battery_current,
            'motor_current_amps': motor_current,
            'ambient_temp_celsius': ambient_temp,
            'odometer_km': odometer,
            'modules_status': mods,
            'vehicle_state': 'disarmed'
        }

        # Generate legacy conditions string for backward compatibility
        legacy_conditions = (
            'PackTemp: h {pack_temp_hi}C, l {pack_temp_low}C, '
            'PackSOC:{soc:3d}%, '
            'Vpack:{pack_voltage:03.3f}V, '
            'MotAmps:{motor_current:4d}, BattAmps:{battery_current:4d}, '
            'Mods: {mods:02b}, '
            'MotTemp:{motor_temp:4d}C, CtrlTemp:{controller_temp:4d}C, '
            'AmbTemp:{ambient_temp:4d}C, '
            'MotRPM:{rpm:4d}, '
            'Odo:{odometer:5d}km').format(
                pack_temp_hi=pack_temp_hi,
                pack_temp_low=pack_temp_low,
                soc=soc,
                pack_voltage=pack_voltage,
                motor_temp=motor_temp,
                controller_temp=controller_temp,
                rpm=rpm,
                battery_current=battery_current,
                mods=mods,
                motor_current=motor_current,
                ambient_temp=ambient_temp,
                odometer=odometer)

        return {
            'event': 'Disarmed',
            'structured_data': structured_data,  # NEW: Direct structured data
            'conditions': legacy_conditions  # LEGACY: For backward compatibility
        }

    # Classic (REV0/REV1) MBB entry types named by the MBB firmware's own
    # event-log renderer: the "dumpall" console decoder in the MY17 MBB image
    # 75-08036-40 (switch on entry type, default "ERROR: No such event: %d").
    # Field offsets, sizes, signedness and order below are the renderer's own
    # reads, taken from the disassembly; payload lengths are the log writer's
    # own immediate lengths. Every layout was re-checked against the full
    # classic MBB population through the real entry walker. Evidence:
    # analysis/mbb_firmware_strings.md. Any length the firmware does not
    # write falls back to unhandled_entry_format(), exactly as before.

    @classmethod
    def battery_contactor_closed(cls, x):
        # Extract binary data once
        module_number = BinaryTools.unpack('uint8', x, 0x0)

        # Build structured data
        structured_data = {
            'module_number': module_number,
            'contactor_state': 'closed',
            'contactor_closed': True,
            'event_type': 'contactor_closure',
            'module_id': f'module_{module_number:02d}'
        }

        return {
            'event': 'Battery module {module:02} contactor closed'.format(module=module_number),
            'structured_data': structured_data,
            'conditions': None  # No legacy conditions needed for this simple event
        }

    @classmethod
    def contactor_closed_or_precharge_failed(cls, x):
        """Type 0x3d carries two different events depending on firmware era,
        told apart by payload length:
        - 1 byte: "Battery module N contactor closed" (module number), the
          original upstream reading. Found in early (2013 model year) MBB
          logs, values 0/1, typically right after a "Module N FETs are now
          Closed" / "Contactor took N ms to close" debug string. Decoded
          by battery_contactor_closed(), unchanged.
        - 4 bytes: "Sevcon Failed To Fully Precharge", see
          sevcon_precharge_failed().
        Any other length falls back to unhandled_entry_format()."""
        if len(x) == 1:
            return cls.battery_contactor_closed(x)
        return cls.sevcon_precharge_failed(x)

    @classmethod
    def sevcon_precharge_failed(cls, x):
        """Type 0x3d: "Sevcon Failed To Fully Precharge (%d mV). Restarting
        Sevcon.", 4 bytes, one uint32 in mV.

        The value is the controller capacitor voltage actually reached when
        the attempt was abandoned, not a shortfall: the writer logs the same
        firmware global that the 0x33 module-status writer stores at its
        offset 0x0e (decoded there as capacitor_voltage_volts, "vcap"), and
        the failure test is 100 * that value / target < 98 percent.
        Before this, every 0x3d entry was read as the 1-byte module-number
        event, which gave 4-byte entries nonsense like "Battery module 233
        contactor closed".
        """
        if len(x) != 4:
            return cls.unhandled_entry_format(0x3d, x)
        capacitor_volt = convert_mv_to_v(BinaryTools.unpack('uint32', x, 0x00))
        return {
            'event': 'Sevcon Failed To Fully Precharge',
            'structured_data': {
                'capacitor_voltage_volts': capacitor_volt,
            },
            'conditions': 'vcap: {vcap:.3f}V. Restarting Sevcon.'.format(vcap=capacitor_volt),
            # Explicit override: determine_log_level() would otherwise read
            # 'FAILED' in the event name and call this ERROR, a side effect
            # of the renaming rather than a deliberate severity choice. Its
            # sibling event, "Precharge Decay Too Steep. Restarting
            # Sevcon.", renders INFO; WARNING is the closest real level to
            # that for an abnormal-but-recovered condition.
            'log_level': 'WARNING',
        }

    @classmethod
    def bms_disable_low_bat(cls, x):
        """Type 0x1c: "BMS Disable - Low Bat", 8 bytes: uint32 pack sum mV,
        uint8 capacity %, uint8 module, uint16 status."""
        if len(x) != 8:
            return cls.unhandled_entry_format(0x1c, x)
        pack_sum_volt = convert_mv_to_v(BinaryTools.unpack('uint32', x, 0x00))
        capacity = BinaryTools.unpack('uint8', x, 0x04)
        module_number = BinaryTools.unpack('uint8', x, 0x05)
        status = BinaryTools.unpack('uint16', x, 0x06)
        return {
            'event': 'BMS Disable - Low Bat',
            'structured_data': {
                'pack_sum_voltage_volts': pack_sum_volt,
                'capacity_percent': capacity,
                'module_number': module_number,
                'status_flags': status,
                'status_hex': f'0x{status:04x}',
            },
            'conditions': 'pack sum: {v:.3f}V, capacity: {c}%, module: {m}, status: 0x{s:04X}'.format(
                v=pack_sum_volt, c=capacity, m=module_number, s=status)
        }

    @classmethod
    def bms_disable_temp(cls, message_type, x):
        """Types 0x1e / 0x1f: "BMS Disable - High Temp" / "BMS Disable - Low
        Temp", 4 bytes: int8 pack temp C, uint8 module, uint16 status. The
        firmware logs -100 C for an invalid thermistor reading; it is kept
        as-is, not reinterpreted."""
        if len(x) != 4:
            return cls.unhandled_entry_format(message_type, x)
        pack_temp = BinaryTools.unpack('int8', x, 0x00)
        module_number = BinaryTools.unpack('uint8', x, 0x01)
        status = BinaryTools.unpack('uint16', x, 0x02)
        return {
            'event': 'BMS Disable - High Temp' if message_type == 0x1e else 'BMS Disable - Low Temp',
            'structured_data': {
                'pack_temp_celsius': pack_temp,
                'module_number': module_number,
                'status_flags': status,
                'status_hex': f'0x{status:04x}',
            },
            'conditions': 'Pack Temp: {t} C, Module: {m}, Status: 0x{s:04X}'.format(
                t=pack_temp, m=module_number, s=status)
        }

    @classmethod
    def batt_temp_status(cls, x):
        """Type 0x20: battery temperature state, 3 bytes: uint8 state (0
        "Batt Temp Okay", 1-2 "Batt High Temp Stage N", 3 "Batt Low Temp"),
        int8 pack temp C, uint8 module. A state byte above 3 has no name in
        the firmware and falls back to the raw report."""
        if len(x) != 3:
            return cls.unhandled_entry_format(0x20, x)
        state_code = BinaryTools.unpack('uint8', x, 0x00)
        if state_code > 3:
            return cls.unhandled_entry_format(0x20, x)
        pack_temp = BinaryTools.unpack('int8', x, 0x01)
        module_number = BinaryTools.unpack('uint8', x, 0x02)
        if state_code == 0:
            event, state = 'Batt Temp Okay', 'okay'
        elif state_code == 3:
            event, state = 'Batt Low Temp', 'low'
        else:
            event, state = 'Batt High Temp Stage {n}'.format(n=state_code), 'high'
        structured_data = {'state': state}
        if state == 'high':
            structured_data['stage'] = state_code
        structured_data['pack_temp_celsius'] = pack_temp
        structured_data['module_number'] = module_number
        return {
            'event': event,
            'structured_data': structured_data,
            'conditions': 'Pack Temp: {t} C, Module: {m}'.format(t=pack_temp, m=module_number)
        }

    @classmethod
    def high_motor_controller_temp(cls, x):
        """Type 0x26: "High Mot/Ctrl", 6 bytes: uint16 motor temp C, uint16
        controller temp C. The firmware renderer never reads bytes 4-5, so
        they are not identified and stay in raw_hex with the rest of the
        payload."""
        if len(x) != 6:
            return cls.unhandled_entry_format(0x26, x)
        motor_temp = BinaryTools.unpack('uint16', x, 0x00)
        controller_temp = BinaryTools.unpack('uint16', x, 0x02)
        return {
            'event': 'High Mot/Ctrl',
            'structured_data': {
                'motor_temp_celsius': motor_temp,
                'controller_temp_celsius': controller_temp,
                'raw_hex': bytes(x).hex(),
            },
            'conditions': 'Mot: {m}C, Ctrl: {c}C'.format(m=motor_temp, c=controller_temp)
        }

    @classmethod
    def exceeded_max_charge_amps(cls, x):
        """Type 0x35: "Exceeded Max Charge Amps", two forms, both handled by
        the firmware renderer's own length branch:
        - 5 bytes: uint8 module, int8 amps exceeded, uint8 seconds exceeded,
          int16 amps at log
        - 6 bytes: uint8 module, int16 amps exceeded, uint8 seconds
          exceeded, int16 amps at log
        Charging current is negative in this log's sign convention."""
        if len(x) == 5:
            exceeded = BinaryTools.unpack('int8', x, 0x01)
            seconds = BinaryTools.unpack('uint8', x, 0x02)
            at_log = BinaryTools.unpack('int16', x, 0x03)
        elif len(x) == 6:
            exceeded = BinaryTools.unpack('int16', x, 0x01)
            seconds = BinaryTools.unpack('uint8', x, 0x03)
            at_log = BinaryTools.unpack('int16', x, 0x04)
        else:
            return cls.unhandled_entry_format(0x35, x)
        module_number = BinaryTools.unpack('uint8', x, 0x00)
        return {
            'event': 'Exceeded Max Charge Amps',
            'structured_data': {
                'module_number': module_number,
                'exceeded_current_amps': exceeded,
                'exceeded_seconds': seconds,
                'current_at_log_amps': at_log,
            },
            'conditions': 'modnum: {m}, amps_exceeded: {e}, sec_exceeded: {s}, amps_at_log: {a}'.format(
                m=module_number, e=exceeded, s=seconds, a=at_log)
        }

    @classmethod
    def vehicle_state_telemetry(cls, x, firmware=None, timestamp=None):
        """Parse Type 81 (0x51) - Vehicle State Telemetry (64 or 68 bytes).

        Bytes 0-3 are the entry's own sub-second timestamp fraction and bytes
        4-5 the sequence/marker prefix every FST entry type shares
        (Gen2.fst_entry_prefix); bytes 6-7 are always zero.

        SOC, pack voltage and battery current sit at payload 26 (u8), 27
        (u32 LE, mV) and 31 (i32 LE, mA), immediately before the state tag
        at 35: voltage 79.9-117.6 V, SOC/voltage correlation 0.98 per VIN,
        charging current negative. In HIB the voltage and current are almost
        always zero (98.3% / 98.4%). They are None, not zero, when the BMS
        validity flag at tag-25 says the BMS is not reporting
        (telemetry_pack_fields).

        The temperatures at bytes 44/48/52/56/60 (tag+9..+25) are read as
        signed 32-bit values with temp_flags handling by
        telemetry_extended_fields (ambient_temperature_c, motor_temp_c,
        inverter_temp_c, pack_temperature_warmest_c,
        pack_temperature_coldest_c). Read as unsigned bytes, -1 C shows as
        255 C and a failed sensor as a real 0 C reading.

        Byte 5 (marker) is exposed raw and unlabeled, same as every other FST
        entry type.

        Real payloads are 64 or 68 bytes (roughly even split); anything else
        falls back to the raw-hex report, consistent with the length gates in
        state_snapshot/vehicle_state_telemetry_tier.
        """
        if len(x) not in cls.VEHICLE_STATE_TELEMETRY_LENGTHS:
            return cls.unhandled_entry_format(0x51, x)

        tag_bytes = bytes(x[35:39])
        state = tag_bytes.rstrip(b'\x00').decode('ascii', errors='replace')
        if state not in cls.TELEMETRY_TAGS or tag_bytes != state.encode('ascii').ljust(4, b'\x00'):
            return cls.unhandled_entry_format(0x51, x)

        prefix = cls.fst_entry_prefix(x)
        if prefix['subsecond_us'] > cls.FST_SUBSECOND_MAX_US:
            return cls.unhandled_entry_format(0x51, x)

        soc, pack_volts, pack_amps, pack_conditions = cls.telemetry_pack_fields(x, 35)

        structured_data = {'vehicle_state': state}
        structured_data.update(prefix)
        structured_data['state_of_charge_percent'] = soc
        structured_data['pack_voltage_volts'] = pack_volts
        structured_data['battery_current_amps'] = pack_amps
        extended, extended_conditions = cls.telemetry_extended_fields(0x51, x, 35, firmware, timestamp)
        structured_data.update(extended)
        structured_data['raw_hex'] = bytes(x).hex()

        conditions = (
            f"State: {state}, "
            f"{pack_conditions}, "
            f"{extended_conditions}"
        )

        # Determine event name based on state - riding states show as "Riding" for plotting compatibility
        if state in ['RUN']:  # Active states that should show as "Riding"
            event_name = 'Riding'
        else:
            event_name = f'Vehicle State ({state})'

        return {
            'event': event_name,
            'structured_data': structured_data,  # NEW: Direct structured data
            'conditions': conditions  # Human-readable conditions with units
        }

    @classmethod
    def sensor_data(cls, x):
        """Parse Type 84 (0x54) - Sensor Data (22 bytes)

        Optimized Gen2 parser - generates structured data directly from binary.
        Returns structured sensor telemetry with both human-readable conditions and structured JSON data.
        """
        if len(x) < 22:
            return cls.unhandled_entry_format(0x54, x)

        # Extract binary data using BinaryTools.unpack()
        odometer_m = BinaryTools.unpack('uint32', x, 0)      # Distance in meters
        sensor1 = BinaryTools.unpack('uint32', x, 4)         # Sensor value 1
        sensor2 = BinaryTools.unpack('uint32', x, 8)         # Sensor value 2
        sensor3 = BinaryTools.unpack('uint32', x, 12)        # Sensor value 3
        sensor4 = BinaryTools.unpack('uint32', x, 16)        # Sensor value 4
        status = BinaryTools.unpack('uint16', x, 20)         # Status flags

        # Convert derived values
        odometer_km = odometer_m // 1000  # Convert meters to kilometers

        # Create structured data
        structured_data = {
            'odometer_meters': odometer_m,
            'odometer_km': odometer_km,
            'sensor_1_value': sensor1,
            'sensor_2_value': sensor2,
            'sensor_3_value': sensor3,
            'sensor_4_value': sensor4,
            'status_flags': status,
            'status_hex': f'0x{status:04x}'
        }

        # Generate human-readable conditions with units
        conditions = (
            f"Odometer: {odometer_km}km, "
            f"Sensor1: {sensor1}, Sensor2: {sensor2}, "
            f"Sensor3: {sensor3}, Sensor4: {sensor4}, "
            f"Status: 0x{status:04x}"
        )

        return {
            'event': 'Sensor Data',
            'structured_data': structured_data,  # NEW: Direct structured data
            'conditions': conditions  # Human-readable conditions with units
        }

    # Entry type 0x54 in FST/Gen3 MBB files: torque info, 22 bytes. Layout
    # from John Myers' (atomicdog) Gen3 log format datasheet; payload offset
    # = datasheet offset + 6 (the shared prefix, see fst_entry_prefix). All
    # four values are little-endian s32:
    #    6  torque, micro-Nm
    #   10  torque demand, percent x 10, -1000..1000, negative = regen
    #   14  the datasheet's filtered_motor_power_w. Not an instantaneous
    #       power: it is about 1% of pack V x I, climbs steadily through a
    #       ride and restarts near 0 on entering RUN, so it is exposed raw
    #       with no unit
    #   18  discharge power limit, W; -1 when the BMS is not active
    # Checked against the 0x51-0x53 telemetry entry of the same second:
    # torque x omega / (pack V x pack I) has a median near 0.97 in RUN at
    # rpm > 500 with pack V x I above 3 kW (motor efficiency, confirming the
    # micro-Nm scale), torque is positive while driving and negative in
    # regen, and the power limit is -1 in HIB and PWSU.
    TORQUE_INFO_LENGTH = 22
    TORQUE_INFO_POWER_LIMIT_INACTIVE = -1

    @classmethod
    def torque_info(cls, x):
        """Type 0x54 - Torque Info (FST/Gen3 MBB, 22 bytes): see the
        layout comment above. A payload that is not exactly 22 bytes, or
        whose sub-second value is above FST_SUBSECOND_MAX_US, falls back to
        the raw-hex report unhandled_entry_format() gives this type."""
        if len(x) != cls.TORQUE_INFO_LENGTH:
            return cls.unhandled_entry_format(0x54, x)
        prefix = cls.fst_entry_prefix(x)
        if prefix['subsecond_us'] > cls.FST_SUBSECOND_MAX_US:
            return cls.unhandled_entry_format(0x54, x)

        torque_unm = BinaryTools.unpack('int32', x, 6)
        demand_x10 = BinaryTools.unpack('int32', x, 10)
        filtered_power_raw = BinaryTools.unpack('int32', x, 14)
        power_limit = BinaryTools.unpack('int32', x, 18)
        limit_active = power_limit != cls.TORQUE_INFO_POWER_LIMIT_INACTIVE

        structured_data = dict(prefix)
        structured_data['torque_nm'] = torque_unm / 1e6
        structured_data['torque_demand_percent'] = demand_x10 / 10
        structured_data['filtered_motor_power_raw'] = filtered_power_raw
        structured_data['discharge_power_limit_watts'] = power_limit if limit_active else None
        structured_data['bms_power_limit_active'] = limit_active

        limit_text = f"{power_limit} W" if limit_active else "BMS not active"
        return {
            'event': 'Torque Info',
            'conditions': (f"Torque: {structured_data['torque_nm']} Nm, "
                           f"Demand: {structured_data['torque_demand_percent']}%, "
                           f"Filtered motor power (raw): {filtered_power_raw}, "
                           f"Discharge power limit: {limit_text}"),
            'structured_data': structured_data
        }

    @classmethod
    def type_from_block(cls, unescaped_block):
        return BinaryTools.unpack('uint8', unescaped_block, 0x00)

    @classmethod
    def get_message_type_description(cls, message_type):
        """Get descriptive name for log entry message types based on log_structure.md"""
        descriptions = {
            0x00: "Board Status",
            0x01: "Board Status",
            0x02: "High Throttle Disable",
            0x03: "BMS Discharge Level",
            0x04: "BMS Charge Full",
            0x05: "BMS Unknown Type 5",
            0x06: "BMS Discharge Low",
            0x08: "BMS System State",
            0x09: "Key State",
            0x0b: "BMS SOC Adjusted for Voltage",
            0x0d: "BMS Current Sensor Zeroed",
            0x0e: "BMS Unknown Type 14",
            0x0f: "BMS Long Term Storage Stats",
            0x10: "BMS Hibernate State",
            0x11: "BMS Chassis Isolation Fault",
            0x12: "BMS Reflash",
            0x13: "BMS CAN Node ID Changed",
            0x15: "BMS Contactor State",
            0x16: "BMS Discharge Cutback",
            0x18: "BMS Contactor Drive",
            0x1c: "BMS Disable - Low Bat",
            0x1e: "BMS Disable - High Temp",
            0x1f: "BMS Disable - Low Temp",
            0x20: "Batt Temp",
            0x26: "High Mot/Ctrl",
            0x28: "Battery CAN Link Up",
            0x29: "Battery CAN Link Down",
            0x2a: "Sevcon CAN Link Up",
            0x2b: "Sevcon CAN Link Down",
            0x2c: "Riding Status",
            0x2d: "Charging Status",
            0x2f: "Sevcon Status",
            0x30: "Charger Status",
            0x31: "MBB BMS Isolation Fault",
            0x32: "Firmware Build Info",
            0x33: "Battery Module Status",
            0x34: "Power State",
            0x35: "Exceeded Max Charge Amps",
            0x36: "Sevcon Power State",
            0x37: "MBB BT RX Buffer Overflow",
            0x38: "Bluetooth State",
            0x39: "Battery Discharge Current Limited",
            0x3a: "Low Chassis Isolation",
            0x3b: "Precharge Decay Too Steep",
            0x3c: "Disarmed Status",
            0x3d: "Sevcon Failed To Fully Precharge",
            0x3e: "Cell Voltages",
            0x51: "Vehicle State Telemetry",  # Type 81 (0x51)
            0x52: "Unknown Type 82",          # Type 82 (0x52) - appears in new format
            0x54: "Sensor Data",              # Type 84 (0x54)
            0xfb: "System Information",       # Type 251 (0xfb)
            0xfd: "Debug String"
        }
        return descriptions.get(message_type, f"Unknown Type {message_type}")

    @classmethod
    def unhandled_entry_format(cls, message_type, x):
        description = cls.get_message_type_description(message_type)

        # For completely unknown/unhandled types, show raw data
        if not x or len(x) == 0:
            return {
                'event': description,
                'conditions': 'No additional data'
            }

        # Try to provide meaningful interpretation for common patterns
        conditions = f'Raw data: {display_bytes_hex(x)}'

        # Check for specific patterns that might be meaningful
        if len(x) == 1:
            byte_val = BinaryTools.unpack('uint8', x, 0x00)
            conditions += f' (decimal: {byte_val})'
        elif len(x) == 2:
            word_val = BinaryTools.unpack('uint16', x, 0x00)
            conditions += f' (decimal: {word_val}, 0x{word_val:04X})'
            # Check for specific known values
            if word_val == 0x550A:
                conditions += ' [Possible reference: 0x550A]'
            elif word_val == 0x553A:
                conditions += ' [Possible reference: 0x553A]'
        elif len(x) == 4:
            dword_val = BinaryTools.unpack('uint32', x, 0x00)
            conditions += f' (decimal: {dword_val}, 0x{dword_val:08X})'

        # Try to detect if it might be ASCII text
        try:
            ascii_text = x.decode('ascii').rstrip('\x00')
            if ascii_text.isprintable() and len(ascii_text) > 1:
                conditions += f' [ASCII: "{ascii_text}"]'
        except:
            pass

        return {
            'event': description,
            'conditions': conditions
        }

    @classmethod
    def _entry_parsers(cls, log_type=None, rev3=False):
        """The message_type -> decoder dict parse_entry() dispatches through.
        Factored out (pure extraction, no behavior change) so
        collect_paged_bms_entries() can reuse the exact same dispatch table
        rather than duplicating it.

        One shared table across MBB and BMS files, with a narrow,
        explicit override for the two type ids the classic MBB and BMS
        firmwares both use for unrelated events:
        0x10/0x11 decode as BMS Hibernate /
        Chassis Isolation Fault by default (log_type omitted, 'BMS', or
        'Unknown Type' - the existing, unchanged behavior for anything not
        confirmed MBB), and as the MBB firmware's own BMS Throt En/Re-
        enable Wire events only when log_type is definitely 'MBB'
        (LogFile.log_type_mbb). rev3 is True for log_version REV3 files;
        with it, 0x54 decodes as torque info unless log_type is BMS. Every
        other type id is unaffected by log_type and rev3."""
        parsers = {
            # Unknown entry types to be added when defined: type, length, source, example
            0x01: cls.board_status,
            # 0x02: unknown, 2, 6350_MBB_2016-04-12, 0x02 0x2e 0x11 ???
            0x03: cls.bms_discharge_level,
            0x04: cls.bms_charge_full,
            0x05: BinaryTools.bms_unknown_type_5,
            0x06: cls.bms_discharge_low,
            0x08: cls.bms_system_state,
            0x09: cls.key_state,
            0x0b: cls.bms_soc_adj_voltage,
            0x0d: cls.bms_curr_sens_zero,
            0x0e: BinaryTools.bms_unknown_type_14,
            0x0f: cls.bms_storage_stats,
            0x10: cls.bms_state,
            0x11: cls.bms_isolation_fault,
            0x12: cls.bms_reflash,
            0x13: cls.bms_change_can_id,
            0x15: cls.bms_contactor_state,
            0x16: cls.bms_discharge_cut,
            0x18: cls.bms_contactor_drive,
            0x1c: cls.bms_disable_low_bat,
            0x1e: lambda m: cls.bms_disable_temp(0x1e, m),
            0x1f: lambda m: cls.bms_disable_temp(0x1f, m),
            0x20: cls.batt_temp_status,
            0x26: cls.high_motor_controller_temp,
            0x28: cls.battery_can_link_up,
            0x29: cls.battery_can_link_down,
            0x2a: cls.sevcon_can_link_up,
            0x2b: cls.sevcon_can_link_down,
            0x2c: cls.run_status,
            0x2d: cls.charging_status,
            0x2f: cls.sevcon_status,
            0x30: cls.charger_status,
            # 0x31: unknown, 1, 6350_MBB_2016-04-12, 0x31 0x00 ???
            0x32: cls.firmware_build_info,
            0x33: cls.battery_status,
            0x34: cls.power_state,
            0x35: cls.exceeded_max_charge_amps,
            0x36: cls.sevcon_power_state,
            0x37: BinaryTools.mbb_bt_rx_buffer_overflow,
            # 0x37: unknown, 0, 3558_MBB_2016-12-25, 0x37  ???
            0x38: cls.show_bluetooth_state,
            0x39: cls.battery_discharge_current_limited,
            0x3a: cls.low_chassis_isolation,
            0x3b: cls.precharge_decay_too_steep,
            0x3c: cls.disarmed_status,
            0x3d: cls.contactor_closed_or_precharge_failed,
            0x48: cls.charger_info,             # Type 72
            0x4b: lambda m: cls.state_snapshot_dispatch(0x4b, m),  # Type 75
            0x4c: lambda m: cls.state_snapshot_dispatch(0x4c, m),  # Type 76
            0x4d: lambda m: cls.state_snapshot_dispatch(0x4d, m),  # Type 77
            0x4e: cls.gen3_firmware_build_info,  # Type 78
            0x4f: cls.queue_full,               # Type 79
            0x51: cls.vehicle_state_telemetry,  # Type 81
            0x52: lambda m: cls.vehicle_state_telemetry_tier(0x52, m),  # Type 82
            0x53: lambda m: cls.vehicle_state_telemetry_tier(0x53, m),  # Type 83
            0x54: cls.sensor_data,              # Type 84
            0xfb: cls.mbb_system_information,   # Type 251
            0xfd: cls.debug_message
        }
        if rev3:
            # log_version REV3: on FST/Gen3 files the 0xFD payload starts with
            # the 6-byte entry prefix, so the message is not at byte 0.
            parsers[0xfd] = cls.gen3_debug_message
        if log_type == LogFile.log_type_mbb:
            parsers[0x10] = cls.mbb_throttle_enable_wire_disable
            parsers[0x11] = cls.mbb_throttle_enable_wire_reenable
        if rev3 and log_type != LogFile.log_type_bms:
            # FST/Gen3 MBB: 0x54 is torque info. Unknown Type is included
            # because some FST/Gen3 MBB headers carry an escape byte before
            # the "MBB" device name, which moves it off the offset
            # LogFile.get_log_type() checks. No FST/Gen3 BMS file has been
            # seen with a 0x54 entry. Every other file keeps sensor_data().
            parsers[0x54] = cls.torque_info
        return parsers

    # The FST/Gen3 BMS page format (131,328-byte files; see
    # analysis/pattern_00f0ff00_entries_and_ecuid_outliers.md): every
    # 128-byte page after the first starts with this literal 4-byte marker,
    # overwriting whatever entry bytes were there. PAGE_SIZE is that stride.
    PAGE_MARKER = b'\x00\xf0\xff\x00'
    PAGE_SIZE = 128

    @classmethod
    def is_paged_bms_format(cls, buf):
        """True if buf is the FST/Gen3 BMS page format: the marker present
        at the start of the second and third 128-byte pages. Two pages, not
        one, so a single coincidental 4-byte match elsewhere can't trigger
        this - confirmed absent from every Gen3 MBB and 131,200-byte file
        checked (0 of 418 plus 453), present in 100% of 131,328-byte files
        checked (291 of 291)."""
        if len(buf) < cls.PAGE_SIZE * 3:
            return False
        return (bytes(buf[cls.PAGE_SIZE:cls.PAGE_SIZE + 4]) == cls.PAGE_MARKER
                and bytes(buf[cls.PAGE_SIZE * 2:cls.PAGE_SIZE * 2 + 4]) == cls.PAGE_MARKER)

    @classmethod
    def _marker_corrupted_entry(cls, event_suffix, corrupted_byte_count, undecoded_tail):
        """A synthetic entry for bytes the page marker destroyed - either an
        entry's type/timestamp header (found via a real 0xb2) or its entire
        header including 0xb2 itself (recovered from a gap the resync walk
        would otherwise silently skip). corrupted_byte_count covers exactly
        the marker's own bytes (plus, for a recovered gap, whatever
        unreadable bytes preceded it - never guessed at, just counted);
        undecoded_tail is what's left after the marker, real surviving
        bytes of unknown type, kept raw rather than interpreted. Per the
        standing text-rendering convention (Gen2.corrupted_span_display /
        undecoded_hex_display / mark_bytes_corrupted)."""
        structured_data = {}
        cls.mark_bytes_corrupted(structured_data, corrupted_byte_count)
        conditions = cls.corrupted_span_display(corrupted_byte_count)
        if undecoded_tail:
            structured_data['raw_hex'] = bytes(undecoded_tail).hex()
            conditions += cls.undecoded_hex_display(undecoded_tail)
        return {
            'event': 'Corrupted Entry' + event_suffix,
            'conditions': conditions,
            'structured_data': structured_data,
            'time': 'Unknown',
            'original_timestamp': None,
            'message_type': 'CORRUPTED',
            'log_level': 'WARNING',
        }

    @classmethod
    def _enumerate_structured_fields(cls, data, prefix=''):
        """Every (dotted path, value) leaf pair in a decoder's
        structured_data, excluding raw_hex (undecoded bytes are never a
        corruption candidate, they are already marked undecoded). Path
        convention: dot for a dict key, [i] for a list index."""
        out = []
        if isinstance(data, dict):
            for k, v in data.items():
                if k == 'raw_hex':
                    continue
                p = f'{prefix}.{k}' if prefix else str(k)
                if isinstance(v, (dict, list)):
                    out.extend(cls._enumerate_structured_fields(v, p))
                else:
                    out.append((p, v))
        elif isinstance(data, list):
            for i, v in enumerate(data):
                p = f'{prefix}[{i}]'
                if isinstance(v, (dict, list)):
                    out.extend(cls._enumerate_structured_fields(v, p))
                else:
                    out.append((p, v))
        return out

    @classmethod
    def _set_structured_field(cls, data, path, value):
        """Navigate a dotted path as produced by _enumerate_structured_fields
        and overwrite that one leaf value in place."""
        parts = []
        for part in path.split('.'):
            if '[' in part:
                key, idx = part[:part.index('[')], int(part[part.index('[') + 1:-1])
                if key:
                    parts.append(key)
                parts.append(idx)
            else:
                parts.append(part)
        node = data
        for p in parts[:-1]:
            node = node[p]
        node[parts[-1]] = value

    @classmethod
    def _withhold_marker_corrupted_fields(cls, structured_data, entry_parser, buf, start, end, message_type):
        """If any decoded (non-raw_hex) field's own source bytes overlap the
        page marker, withhold that field's value instead of showing one the
        marker may have altered - the original bytes are gone, so the value
        cannot be recovered or verified. Detected with a perturbation test:
        redecode the
        entry's raw (still-escaped) bytes with the marker's own byte range
        replaced by two different fillers (0x00, then 0xAA); any field whose
        decoded value differs from the baseline under either filler had its
        source bytes overwritten by the marker. Generic by construction - no
        per-type field list to keep in sync as decoders change.

        Mutates structured_data in place. Never sets bytes_corrupted /
        corrupted_byte_count - those mean the entry's own type or header was
        destroyed, a different and more severe condition; this is a same-entry,
        per-field concern only.

        Takes the raw buffer and this entry's own [start, end) span rather
        than an already-sliced raw_escaped copy: the marker can straddle two
        entries' boundary (up to 3 of its 4 bytes on either side belong to a
        neighbor), so detection searches a window 3 bytes wider on each side
        and clips each occurrence to this entry's own [start+2, end) range -
        requiring the full 4-byte pattern to be locally contained within one
        entry's own bytes silently missed these, found only by this fix's
        own regression run over real logs."""
        escaped_start = start + 2
        raw_escaped = bytes(buf[escaped_start:end])
        if not raw_escaped:
            return
        window_start = max(0, escaped_start - 3)
        window = bytes(buf[window_start:end + 3])
        marker_at = []
        pos = window.find(cls.PAGE_MARKER)
        while pos != -1:
            abs_pos = window_start + pos
            rel_start = max(0, abs_pos - escaped_start)
            rel_end = min(len(raw_escaped), abs_pos + 4 - escaped_start)
            if rel_end > rel_start:
                marker_at.append((rel_start, rel_end))
            pos = window.find(cls.PAGE_MARKER, pos + 1)
        if not marker_at:
            return

        baseline_fields = dict(cls._enumerate_structured_fields(structured_data))
        if not baseline_fields:
            return

        contaminated = set()
        for filler in (0x00, 0xAA):
            modified = bytearray(raw_escaped)
            for rel_start, rel_end in marker_at:
                modified[rel_start:rel_end] = bytes([filler]) * (rel_end - rel_start)
            try:
                modified_unescaped = BinaryTools.unescape_block(modified)
            except Exception:
                continue
            if (len(modified_unescaped) < 4
                    or bytes(modified_unescaped[0:4]) == cls.PAGE_MARKER
                    or cls.type_from_block(modified_unescaped) != message_type):
                # The perturbation itself pushed this entry into looking
                # type-destroyed, or changed its own type id - a more severe
                # effect than a single field changing value. Not observed in
                # the real logs checked (0 of ~75,000 marker-touched
                # entries), but handled conservatively rather than assumed
                # impossible: skip this filler run rather than compare
                # fields across two different decodes of two different types.
                continue
            try:
                modified_entry = entry_parser(modified_unescaped[0x05:])
            except Exception:
                # Not testable under this filler (the real logs checked
                # had zero such cases too); skip rather than guess.
                continue
            modified_fields = dict(cls._enumerate_structured_fields(
                modified_entry.get('structured_data') or {}))
            _missing = object()
            for path in set(baseline_fields) | set(modified_fields):
                if baseline_fields.get(path, _missing) != modified_fields.get(path, _missing):
                    contaminated.add(path)

        if contaminated:
            for path in contaminated:
                cls._set_structured_field(structured_data, path, None)
            structured_data['corrupted_fields'] = sorted(contaminated)

    @classmethod
    def _sort_timestamp_for(cls, entry):
        """Same time_str -> sort_timestamp logic
        LogData._collect_and_process_entries' REV0/REV1/REV3 loop already
        uses, factored out so collect_paged_bms_entries can build
        (sort_timestamp, entry, entry_num) tuples in exactly the same shape."""
        time_str = entry.get('time', '0')
        if isinstance(time_str, str) and time_str.isdigit():
            return int(time_str)
        try:
            try:
                parsed_time = datetime.strptime(time_str, ZERO_TIME_FORMAT)
            except ValueError:
                parsed_time = datetime.strptime(time_str, '%m/%d/%Y %H:%M:%S')
            return 0 if parsed_time.year > 2030 else parsed_time.timestamp()
        except Exception:
            return 0

    # FST/Gen3 log header entry (type 0xfb), offsets in the un-escaped entry
    # including its 0xb2 and length bytes. The device name field is 10 bytes
    # at 0x0d. The BMS fields follow John Myers' (atomicdog) Gen3 datasheet.
    FST_DEVICE_NAME_WINDOW = (0x0b, 0x12)   # device name searched within these bytes
    FST_BMS_HEADER_FIELDS = (
        # (header key, offset, size, kind)
        ('Module model', 0x17, 16, 'text'),
        ('BMS serial number', 0x38, 16, 'serial'),
        ('BCBM id', 0x48, 16, 'serial'),
        ('Firmware part', 0x58, 16, 'part'),
        ('Firmware rev.', 0x68, 2, 'u16'),
        ('Firmware build', 0x6a, 2, 'u16'),
    )
    FST_BMS_ANCHOR = re.compile(rb'\d\d-\d{5}\x00')   # firmware part, e.g. 75-08274
    # Entry types that occur on one FST/Gen3 board only (datasheet type lists:
    # MBB 0x46-0x54, BMS 0x4b-0x8d; 0xfb and 0xfd are written by both).
    FST_MBB_ONLY_TYPES = range(0x46, 0x4b)
    FST_BMS_ONLY_TYPES = range(0x55, 0x8e)

    @classmethod
    def fst_header_entry(cls, raw):
        """The un-escaped first entry of an FST/Gen3 file, 0xb2 and length
        byte included, or None when the file does not start with one."""
        if not cls.is_fst_platform_file(raw):
            return None
        length = raw[1]
        return bytes([raw[0], length]) + bytes(BinaryTools.unescape_block(bytearray(raw[2:length])))

    @classmethod
    def fst_device_name(cls, header):
        """'MBB' or 'BMS' from the device name field of an un-escaped FST/Gen3
        header entry, or None. A byte lost or added during download moves or
        damages the name, so it is searched a few bytes either side of 0x0d:
        'MBB', 'BMS' (which also matches the 'BBMS' damage), and 'MS' followed
        by a NUL, the 'BMS' damage where the 'B' is lost."""
        lo, hi = cls.FST_DEVICE_NAME_WINDOW
        window = header[lo:hi]
        found = {name for name in ('MBB', 'BMS') if name.encode() in window}
        if not found and b'MS\x00' in window:
            found = {'BMS'}
        return found.pop() if len(found) == 1 else None

    @classmethod
    def fst_board_from_entry_types(cls, raw):
        """'MBB' or 'BMS' from entry types that occur on one FST/Gen3 board
        only, or None. Used when the header's device name is unreadable. The
        paged BMS page marker is BMS only; otherwise the 0xb2-framed entries
        are walked by their length bytes and their type bytes are counted
        against FST_MBB_ONLY_TYPES and FST_BMS_ONLY_TYPES. The answer is
        given only when one side has hits and the other has none."""
        if cls.is_paged_bms_format(raw):
            return 'BMS'
        mbb = bms = 0
        pos = raw.find(b'\xb2')
        while 0 <= pos < len(raw) - 2:
            length = raw[pos + 1]
            entry_type = raw[pos + 2]
            if entry_type in cls.FST_MBB_ONLY_TYPES:
                mbb += 1
            elif entry_type in cls.FST_BMS_ONLY_TYPES:
                bms += 1
            pos = raw.find(b'\xb2', pos + max(length, 2))
        if mbb and not bms:
            return 'MBB'
        if bms and not mbb:
            return 'BMS'
        return None

    @classmethod
    def fst_log_type(cls, raw):
        """'MBB' or 'BMS' for an FST/Gen3 file: the header's device name,
        else entry-type evidence; None when neither decides."""
        header = cls.fst_header_entry(raw)
        if header is None:
            return None
        return cls.fst_device_name(header) or cls.fst_board_from_entry_types(raw)

    @classmethod
    def fst_bms_header_fields(cls, header):
        """The BMS fields of an un-escaped FST/Gen3 BMS header entry, as an
        ordered list of (header key, value). Readable fields only: a field is
        left out when it is not where it should be.

        A byte lost before the device name moves every later field one byte
        early; a byte added inside the device name ('BBMS', with one NUL pad
        dropped) leaves them in place. The shift is taken from the firmware
        part field (two digits, a dash, five digits, NUL) at its datasheet
        offset or one byte either side. Without that anchor nothing is shown,
        rather than values read at a guessed position. Text fields must be
        printable and NUL-terminated inside the field; a text field that
        fails, or a number past the end of the entry, is left out."""
        shift = None
        for candidate in (0, -1, 1):
            start = 0x58 + candidate
            if cls.FST_BMS_ANCHOR.match(header, start, start + 16):
                shift = candidate
                break
        if shift is None:
            return []
        fields = []
        for key, offset, size, kind in cls.FST_BMS_HEADER_FIELDS:
            start = offset + shift
            if start + size > len(header):
                continue
            chunk = header[start:start + size]
            if kind == 'u16':
                fields.append((key, struct.unpack('<H', chunk)[0]))
                continue
            if b'\x00' not in chunk:
                continue
            text = chunk.split(b'\x00')[0].decode('ascii', 'replace')
            shape = {'text': r'[\x20-\x7e]{2,}', 'serial': r'[A-Za-z0-9-]{4,}', 'part': r'\d\d-\d{5}'}[kind]
            if re.fullmatch(shape, text):
                fields.append((key, text))
        return fields

    @classmethod
    def is_fst_platform_file(cls, raw):
        """True when a file starts with an FST/Gen3 system information entry:
        0xb2, a length byte, then type 0xfb. FST/Gen3 MBB and BMS downloads
        start this way; legacy-platform ring-buffer files, which the parser
        also reads as log_version REV3, start with an ordinary entry."""
        return len(raw) > 2 and raw[0] == 0xb2 and raw[2] == 0xfb

    @classmethod
    def collect_paged_bms_entries(cls, buf, logger, timezone_offset=None, verbosity_level=1, log_type=None):
        """Marker-aware entry walk for the FST/Gen3 BMS page format
        (is_paged_bms_format()). Builds the same (sort_timestamp,
        entry_payload, entry_num) list LogData._collect_and_process_entries'
        normal REV0/REV1/REV3 loop builds, so it plugs into the same
        downstream interpolation/filter/sort pipeline - but walks the whole
        buffer rather than a fixed entries_count budget (the recovered gap
        entries below have no 0xb2 of their own, so they're never counted
        in that budget; see analysis/fst_page_aware_walker.md for why a
        larger budget alone doesn't fix this without also detecting them).

        Two corrections over the normal walk, both confirmed at full
        population scale (291 files) before implementing:

        - Type destroyed: a real entry is found (0xb2 and length intact),
          but the marker overwrote its type byte and part of its
          timestamp (unescaped_block[0:4] == PAGE_MARKER). Today this
          silently misreads as type 0x00 ("Board Status", a real, different
          type) - confirmed on 5,186 entries. The type and timestamp are
          unrecoverable; the rest of the entry (from byte 4 on) is intact
          and kept in raw_hex.
        - Header destroyed: the marker overwrote the entry's own 0xb2 (and
          usually its length and type too), so the normal resync walk finds
          no 0xb2 there and silently treats the whole span as filler,
          invisible in the output. Recovered when the marker sits within
          the first 3 bytes of the otherwise-unexplained gap before the
          next real 0xb2 (at least 8 bytes total) and real data - not just
          fill - follows the marker; confirmed on 11,136 such gaps, 97.6%
          of every gap this shape could apply to.

        Anything else - a marker elsewhere inside an otherwise normal
        entry, a gap that doesn't fit either shape, a marker on a page
        that was never written (all-0xff) - is left exactly as the normal
        walk already handles it. No byte is reconstructed or guessed at
        anywhere in this function.

        log_type is threaded through to _entry_parsers() for the same
        0x10/0x11 file-type routing parse_entry() applies.
        This walker only ever runs on the
        131,328-byte FST/Gen3 BMS page format (is_paged_bms_format()),
        which is BMS-only in every file checked, so passing 'BMS' or
        omitting log_type has the same effect in practice; it is threaded
        through anyway so the two walkers stay consistent rather than one
        silently depending on a platform fact the other doesn't rely on.
        """
        n = len(buf)
        # This page format only occurs in log_version REV3 files.
        parsers = cls._entry_parsers(log_type, rev3=True)

        # Pass 1: find every entry's (start, length) exactly as the normal
        # resync walk does - same header search, same zero-length handling
        # (a corrupted/absent length byte still yields a span, one byte
        # wide, so the walk cannot freeze) - but unbounded by any
        # entries_count budget, so it reaches the true end of the buffer.
        # This is deliberately a separate pass from Pass 2 below: computing
        # gaps from each entry's own recorded span, rather than from
        # wherever a single combined pass's read_pos happens to be at any
        # given moment, is what makes a zero-length entry's own zero-length
        # handling (which jumps straight to the next real 0xb2) not also
        # silently jump over a marker sitting in the region it jumps past -
        # a real bug an earlier, single-pass version of this function had.
        spans = []
        read_pos = 0
        while read_pos < n:
            addr = read_pos
            while addr < n and buf[addr] != 0xb2:
                addr += 1
            if addr >= n:
                break
            length = buf[addr + 1] if addr + 1 < n else 0
            spans.append((addr, addr + length if length > 0 else addr + 1, length))
            if length > 0:
                read_pos = addr + length
            else:
                nxt = buf.find(b'\xb2', addr + 1)
                read_pos = nxt if nxt > read_pos else read_pos + 1

        collected = []
        entry_num = 0

        def add(entry):
            nonlocal entry_num
            collected.append((cls._sort_timestamp_for(entry), entry, entry_num))
            entry_num += 1

        # Pass 2: walk the spans in byte order, emitting the recovered gap
        # entry immediately before the real entry that follows it -
        # collected_entries must stay in byte order, not "all gaps then all
        # entries", since interpolate_missing_timestamps() (called on this
        # function's return value, same as the normal walk's) fills in a
        # missing timestamp - true for every entry here, gap or type-
        # destroyed alike - from its neighbors' position in the list, not
        # from entry_num.
        prev_end = 0
        for start, end, length in spans:
            gap = buf[prev_end:start]
            if gap:
                marker_pos = gap.find(cls.PAGE_MARKER)
                tail = gap[marker_pos + 4:] if marker_pos != -1 else b''
                if (marker_pos != -1 and marker_pos <= 3 and len(gap) >= 8
                        and set(tail) - {0xff}):
                    add(cls._marker_corrupted_entry(' (header destroyed)', marker_pos + 4, tail))
                # else: an unexplained gap - left unvisited, exactly like
                # the normal walk already does for any resync gap.
            prev_end = end

            try:
                unescaped_block = BinaryTools.unescape_block(buf[start + 2:start + length])
            except Exception as e:
                logger.warning(f'Error parsing entry at {start}: {e}')
                continue

            if len(unescaped_block) >= 4 and bytes(unescaped_block[0:4]) == cls.PAGE_MARKER:
                add(cls._marker_corrupted_entry(' (type destroyed)', 4, unescaped_block[4:]))
                continue

            message_type = cls.type_from_block(unescaped_block)
            message = unescaped_block[0x05:]
            entry_parser = parsers.get(message_type)
            try:
                if entry_parser:
                    entry = entry_parser(message)
                else:
                    entry = cls.unhandled_entry_format(message_type, message)
            except Exception:
                entry = cls.unhandled_entry_format(message_type, message)
                entry['event'] = 'Exception caught: ' + entry['event']

            if entry_parser and entry.get('structured_data') is not None:
                cls._withhold_marker_corrupted_fields(
                    entry['structured_data'], entry_parser, buf, start, start + length, message_type)

            entry['time'] = cls.timestamp_from_event(unescaped_block, timezone_offset=timezone_offset)
            entry['original_timestamp'] = BinaryTools.unpack('uint32', unescaped_block, 0x01)
            if 'structured_data' not in entry:
                improved_event, improved_conditions, *_rest = improve_message_parsing(
                    entry.get('event', ''), entry.get('conditions', ''),
                    verbosity_level=verbosity_level, logger=logger)
                entry['event'] = improved_event
                entry['conditions'] = improved_conditions
            if not entry.get('log_level'):
                entry['log_level'] = event_log_level(entry.get('event', ''))
            entry['message_type'] = f"0x{message_type:X}"
            add(entry)

        return collected

    @classmethod
    def parse_entry(cls, log_data, address, unhandled, logger, timezone_offset=None, verbosity_level=1, log_type=None, rev3=False):
        """
        Parse an individual entry from a LogFile into a human readable form

        log_type (LogFile.log_type_mbb / log_type_bms / log_type_unknown,
        or None) routes the handful of type ids the classic MBB and BMS
        firmwares both use for unrelated events - currently 0x10/0x11 -
        to the right decoder. Omitting it keeps the pre-existing,
        BMS-decoder behavior. See _entry_parsers().

        rev3=True (set by LogData for log_version REV3) selects
        gen3_debug_message() for type 0xFD.
        """
        try:
            header = log_data[address]
        # IndexError: bytearray index out of range
        except IndexError:
            logger.warn("IndexError log_data[%r]: forcing header_bad", address)
            header = 0
        # correct header offset as needed to prevent errors
        header_bad = header != 0xb2
        while header_bad:
            address += 1
            try:
                header = log_data[address]
            except IndexError:
                # IndexError: bytearray index out of range
                logger.warn("IndexError log_data[%r]: forcing header_bad", address)
                header = 0
                header_bad = True
                break
            header_bad = header != 0xb2
        try:
            length = log_data[address + 1]
        # IndexError: bytearray index out of range
        except IndexError:
            length = 0

        unescaped_block = BinaryTools.unescape_block(log_data[address + 0x2:address + length])

        message_type = cls.type_from_block(unescaped_block)
        message = unescaped_block[0x05:]

        parsers = cls._entry_parsers(log_type, rev3=rev3)
        entry_parser = parsers.get(message_type)
        try:
            if entry_parser:
                entry = entry_parser(message)
            else:
                entry = cls.unhandled_entry_format(message_type, message)
        except Exception as e:
            entry = cls.unhandled_entry_format(message_type, message)
            entry['event'] = 'Exception caught: ' + entry['event']
            unhandled += 1

        entry['time'] = cls.timestamp_from_event(unescaped_block, timezone_offset=timezone_offset)
        # Store original raw timestamp for comparison purposes
        entry['original_timestamp'] = BinaryTools.unpack('uint32', unescaped_block, 0x01)

        # Check if Gen2 parser already provided structured data (optimized path)
        has_structured_data = 'structured_data' in entry
        if not has_structured_data:
            # Apply improved message parsing for unoptimized entries
            improved_event, improved_conditions, json_data, has_json_data, was_modified, modification_type = improve_message_parsing(
                entry.get('event', ''), entry.get('conditions', ''), verbosity_level=verbosity_level, logger=logger)
            entry['event'] = improved_event  # Store the improved event
            entry['conditions'] = improved_conditions  # Store the improved conditions

        if not entry.get('log_level'):
            entry['log_level'] = event_log_level(entry.get('event', ''))

        # Always store the numeric message type ID
        entry['message_type'] = f"0x{message_type:X}"

        return length, entry, unhandled


class Gen3TelemetryFirmware:
    """The MBB firmware revision each 0x51 / 0x52 / 0x53 entry of one FST/Gen3
    file was written under, for the fields whose meaning changed between
    revisions (the ambient scale and the flag bit maps, see
    Gen2.telemetry_ambient and Gen2.telemetry_flag_map_is_shifted).

    The header revision is the one at download time. The file's 0x4E
    firmware-updated entries (payload 6 u16 previous revision, payload 8 u16
    new revision, from John Myers' (atomicdog) Gen3 log format datasheet)
    mark where it changed: an entry timestamped before an update was written
    under that update's previous revision. Timestamps, not file positions,
    order the entries, because the log is a ring buffer whose oldest entries
    can sit after newer ones in the file.

    It also records the earliest timestamp of an ambient reading that can
    only be C x 100 (raw value outside Gen2.TELEMETRY_AMBIENT_PLAIN_RANGE,
    scaled value plausible), and the timestamps of 0x4E updates to rev
    18-19, for the rev 20+ rule in Gen2.telemetry_ambient."""

    TELEMETRY_TYPES = {'0x51': 0x51, '0x52': 0x52, '0x53': 0x53}

    def __init__(self, header_rev, updates=(), first_x100_timestamp=None):
        self.header_rev = header_rev if isinstance(header_rev, int) else None
        # (timestamp, previous revision, new revision), newest first
        self.updates = sorted(((t, p, n) for t, p, n in updates if p != n), reverse=True)
        self.first_x100_timestamp = first_x100_timestamp
        self.plain_rev_update_times = [t for t, p, n in self.updates
                                       if n in Gen2.TELEMETRY_AMBIENT_PLAIN_REVS]

    def rev_at(self, timestamp):
        rev = self.header_rev
        for update_time, previous, _new in self.updates:
            if timestamp < update_time:
                rev = previous
        return rev

    def x100_seen_before(self, timestamp):
        first = self.first_x100_timestamp
        if first is None or first > timestamp:
            return False
        return not any(first <= t <= timestamp for t in self.plain_rev_update_times)

    @classmethod
    def _tag_offset(cls, message_type):
        return 35 if message_type == 0x51 else Gen2.TELEMETRY_TIERS[message_type][2]

    @classmethod
    def _decoded_telemetry(cls, payload):
        """(message_type, payload bytes) for an entry the 0x51 / 0x52 / 0x53
        decoder accepted, else None."""
        message_type = cls.TELEMETRY_TYPES.get(payload.get('message_type'))
        structured = payload.get('structured_data')
        if message_type is None or not structured or 'motor_controller_data_valid' not in structured:
            return None
        return message_type, bytearray.fromhex(structured['raw_hex'])

    @classmethod
    def from_entries(cls, header_rev, payloads):
        updates = []
        first_x100 = None
        low, high = Gen2.TELEMETRY_AMBIENT_PLAIN_RANGE
        plausible_low, plausible_high = Gen2.TELEMETRY_AMBIENT_PLAUSIBLE_C
        for payload in payloads:
            timestamp = payload.get('original_timestamp')
            if timestamp is None:
                continue
            structured = payload.get('structured_data') or {}
            if payload.get('message_type') == '0x4E' and payload.get('event') == 'Firmware Build Info' \
                    and 'raw_hex' in structured:
                x = bytes.fromhex(structured['raw_hex'])
                updates.append((timestamp, BinaryTools.unpack('uint16', x, 6), BinaryTools.unpack('uint16', x, 8)))
                continue
            decoded = cls._decoded_telemetry(payload)
            if decoded is None:
                continue
            message_type, x = decoded
            raw = Gen2.telemetry_temperature(x, cls._tag_offset(message_type) + 9, 32768)
            if raw is not None and not low <= raw <= high and plausible_low <= raw / 100.0 <= plausible_high:
                if first_x100 is None or timestamp < first_x100:
                    first_x100 = timestamp
        return cls(header_rev, updates, first_x100)

    @classmethod
    def redecode(cls, collected_entries, header_rev):
        """Decode the 0x51 / 0x52 / 0x53 entries of collected_entries
        ((sort_timestamp, entry, entry_num) tuples from one file) again with
        the file's firmware context, replacing event, conditions and
        structured_data in place."""
        payloads = [entry for _sort, entry, _num in collected_entries]
        firmware = cls.from_entries(header_rev, payloads)
        for entry in payloads:
            decoded = cls._decoded_telemetry(entry)
            if decoded is None:
                continue
            message_type, x = decoded
            timestamp = entry['original_timestamp']
            if message_type == 0x51:
                result = Gen2.vehicle_state_telemetry(x, firmware=firmware, timestamp=timestamp)
            else:
                result = Gen2.vehicle_state_telemetry_tier(message_type, x, firmware=firmware, timestamp=timestamp)
            entry['event'] = result['event']
            entry['conditions'] = result['conditions']
            entry['structured_data'] = result['structured_data']
        return firmware


class Gen3:
    entry_data_fencepost = b'\x00\xb2'
    Entry = namedtuple('Gen3EntryType', ['event', 'time', 'conditions', 'uninterpreted', 'log_level', 'message_type'])
    min_timestamp = datetime.strptime('2019-01-01', '%Y-%M-%d')
    max_timestamp = datetime.now() + timedelta(days=365)

    @classmethod
    def timestamp_is_valid(cls, event_timestamp: datetime):
        return cls.min_timestamp < event_timestamp < cls.max_timestamp

    @classmethod
    def payload_to_entry(cls, entry_payload: bytearray, hex_on_error=False, logger=None, verbosity_level=1) -> Entry:
        timestamp_bytes = list(entry_payload[0:4])
        timestamp_int = int.from_bytes(timestamp_bytes, byteorder='big', signed=False)
        event_timestamp = datetime.fromtimestamp(timestamp_int)
        if not cls.timestamp_is_valid(event_timestamp) and logger:
            logger.warning('Timestamp out of normal range: {}'.format(
                event_timestamp.strftime(ZERO_TIME_FORMAT)))
        # event_counter = BinaryTools.unpack('int16', entry_payload, 4)
        payload_string = BinaryTools.unpack_str(entry_payload, 7, len(entry_payload) - 7).strip()
        event_message = payload_string
        event_conditions = ''
        conditions = OrderedDict()
        conditions_str = ''
        data_payload = None
        try:
            data_fencepost = entry_payload.index(cls.entry_data_fencepost)
            data_payload = entry_payload[data_fencepost + 2:]
        except ValueError:
            pass
        # Clean up the payload string first to remove problematic characters for CSV
        if payload_string:
            payload_string = payload_string.replace('\t', ' ').replace('\n', ' ').replace('\r', ' ')
            payload_string = ''.join(c for c in payload_string if c.isprintable() or c.isspace()).strip()

        if len(payload_string) < 2:
            if hex_on_error:
                event_message = f"Unknown - {display_bytes_hex(entry_payload)}"
            else:
                event_message = "Unknown"
                # conditions_str = 'Payload: ' + display_bytes_hex(entry_payload)
        elif '. ' in payload_string:
            sentences = payload_string.split(sep='. ')
            event_conditions = sentences[-1]
            event_message = '. '.join(sentences[:-1]) if len(sentences) > 2 else sentences[0]
        elif payload_string.startswith('I_('):
            match = re.match(r'(I_)\((.*)\)(.*)', payload_string)
            if match:
                event_message = 'Current'
                key_prefix = match.group(1)
                event_conditions = match.group(2)
                value_suffix = match.group(3)
                kv_parts = event_conditions.split(', ')
                for list_part in kv_parts:
                    if ': ' in list_part:
                        [k, v] = list_part.split(': ', maxsplit=1)
                        conditions[key_prefix + k] = v + value_suffix
                event_conditions = ''
        elif ': ' in payload_string:
            [event_message, event_conditions] = payload_string.split(': ', maxsplit=1)
        elif ' = ' in payload_string:
            [event_message, event_conditions] = payload_string.split(' = ', maxsplit=1)
        elif ' from ' in payload_string and ' to ' in payload_string:
            [event_message, event_conditions] = payload_string.split(' from ', maxsplit=1)
            match = re.match(r'(.*) to (.*)', event_conditions)
            if match:
                conditions['from'] = match.group(1)
                conditions['to'] = match.group(2)
                event_conditions = ''
        else:
            match = re.match(r'([^()]+) \(([^()]+)\)', payload_string)
            if match:
                event_message = match.group(1)
                event_conditions = match.group(2)
        if event_conditions.startswith('V_('):
            match = re.match(r'(V_)\((.*)\)(.*)', event_conditions)
            if match:
                key_prefix = match.group(1)
                event_conditions = match.group(2)
                value_suffix = match.group(3).rstrip(',')
                kv_parts = event_conditions.split(', ')
                for list_part in kv_parts:
                    if ': ' in list_part:
                        [k, v] = list_part.split(': ', maxsplit=1)
                        conditions[key_prefix + k] = v + value_suffix
        elif 'Old: ' in event_conditions and 'New: ' in event_conditions:
            matches = re.search('Old: (0x[0-9a-fA-F]+) New: (0x[0-9a-fA-F]+)', event_conditions)
            if matches:
                old = matches.group(1)
                old_int = int(old, 16)
                old_bits = '{0:b}'.format(old_int)
                new = matches.group(2)
                new_int = int(new, 16)
                new_bits = '{0:b}'.format(new_int)
                if len(new_bits) != len(old_bits):
                    max_len = max(len(new_bits), len(old_bits))
                    bitwise_format = '{0:0' + str(max_len) + 'b}'
                    new_bits = bitwise_format.format(new_int)
                    old_bits = bitwise_format.format(old_int)
                conditions['old'] = old_bits
                conditions['new'] = new_bits
        elif ', ' in event_conditions:
            list_parts = [x.strip() for x in event_conditions.split(', ')]
            for list_part in list_parts:
                if ': ' in list_part:
                    [k, v] = list_part.split(': ', maxsplit=1)
                else:
                    list_part_words = list_part.split(' ')
                    if len(list_part_words) == 2:
                        [k, v] = list_part_words
                    else:
                        k = list_part
                        v = ''
                conditions[k] = v
        if len(conditions) > 0:
            for k, v in conditions.items():
                if conditions_str:
                    conditions_str += ', '
                conditions_str += (k + ': ' + v) if k and v else k or v
        elif event_conditions:
            conditions_str = event_conditions
        # Apply improved message parsing and determine log level
        improved_event, improved_conditions, json_data, has_json_data, was_modified, modification_type = improve_message_parsing(event_message, conditions_str, verbosity_level=verbosity_level, logger=logger)
        log_level = event_log_level(improved_event)
        # Gen3 entries don't have numeric message types, so use "gen3" as identifier
        message_type = "gen3"

        return cls.Entry(improved_event, event_timestamp, improved_conditions,
                         display_bytes_hex(data_payload) if data_payload else '', log_level, message_type)


REV0 = 0
REV1 = 1
REV2 = 2
REV3 = 3  # Ring buffer format (2024+ firmware)
REV_UNKNOWN = -1  # No legacy VIN offset validated and no ring-buffer marker found;
                  # distinct from REV0 so these files aren't silently counted as
                  # successfully-identified REV0 logs. Sorts before REV0-REV3 but
                  # still satisfies `< REV2`, so entry-walking behavior for these
                  # files is unchanged (see get_entries_and_counts).


class LogData(object):
    """
    :type log_version: int
    :type header_info: Dict[str, str]
    :type entries_count: Optional[int]
    :type entries: List[str]
    :type timezone_offset: int
    """

    def __init__(self, log_file: LogFile, timezone_offset=None, verbosity_level=1):
        self.log_file = log_file
        self.timezone_offset = timezone_offset
        self.verbosity_level = verbosity_level
        self.log_version, self.header_info = self.get_version_and_header(log_file)
        self.entries_count, self.entries = self.get_entries_and_counts(log_file)

        # Eager processing: process entries immediately and cache results
        self._processed_entries = None
        self._processing_complete = False
        self._process_entries_eagerly()

    def _process_entries_eagerly(self):
        """Process all entries immediately after LogData creation and cache results."""
        if self._processing_complete:
            return  # Early return for subsequent calls

        try:
            logger = logger_for_input(self.log_file.file_path)
            self._processed_entries = self._collect_and_process_entries(
                logger=logger,
                verbosity_level=self.verbosity_level
            )
            self._processing_complete = True
        except Exception as e:
            # Fall back to lazy processing if eager processing fails
            logger_for_input(self.log_file.file_path).warning(f"Eager processing failed: {e}, falling back to lazy processing")
            self._processed_entries = None
            self._processing_complete = False

    def _get_processed_entries(self, start_time=None, end_time=None):
        """Get cached processed entries with optional time filtering."""
        # Ensure processing is complete
        if not self._processing_complete:
            self._process_entries_eagerly()

        if self._processed_entries is None:
            # Fallback to lazy processing
            logger = logger_for_input(self.log_file.file_path)
            return self._collect_and_process_entries(logger, start_time, end_time, self.verbosity_level)

        # Apply time filtering if needed
        if start_time or end_time:
            return self._filter_processed_entries(self._processed_entries, start_time, end_time)

        return self._processed_entries

    def _filter_processed_entries(self, entries, start_time, end_time):
        """Filter processed entries by time range."""
        if not start_time and not end_time:
            return entries

        filtered_entries = []
        for entry in entries:
            # Use sort_timestamp for filtering if available
            entry_time = entry.sort_timestamp if entry.sort_timestamp and entry.sort_timestamp > 0 else None

            # Skip entries with invalid timestamps
            if entry_time is None:
                continue

            # Apply start time filter
            if start_time and entry_time < start_time:
                continue

            # Apply end time filter
            if end_time and entry_time > end_time:
                continue

            filtered_entries.append(entry)

        return filtered_entries

    def _parse_entry_timestamp(self, time_str: str) -> datetime:
        """Parse entry timestamp string into datetime object."""
        if time_str.isdigit():
            # Invalid/zero timestamp - return epoch
            return datetime.fromtimestamp(0)

        try:
            # Try new ISO format first
            try:
                return datetime.strptime(time_str, ZERO_TIME_FORMAT)
            except ValueError:
                # Fall back to old format for compatibility
                return datetime.strptime(time_str, '%m/%d/%Y %H:%M:%S')
        except ValueError:
            # If all parsing fails, return epoch
            return datetime.fromtimestamp(0)

    def _collect_and_process_entries(self, logger=None, start_time=None, end_time=None, verbosity_level=None):
        """
        Centralized method to collect, parse, filter, and sort all log entries.
        Returns a list of ProcessedLogEntry objects ready for output formatting.
        """
        if not logger:
            logger = logger_for_input(self.log_file.file_path)

        # Use instance verbosity level if not provided
        if verbosity_level is None:
            verbosity_level = getattr(self, 'verbosity_level', 1)

        processed_entries = []

        # The dispatch-relevant type: the file's own log_type, upgraded
        # to MBB when log_type's own filename/magic-string detection
        # landed on Unknown Type but a real, checksum-valid VIN at a
        # known classic offset proves the content is classic MBB anyway
        # (LogFile.has_classic_vin).
        # Never downgrades a definite BMS or MBB call; only fills the
        # Unknown Type gap where a stronger, independent structural
        # signal already exists.
        dispatch_log_type = self.log_file.log_type
        if dispatch_log_type == LogFile.log_type_unknown and self.log_file.has_classic_vin:
            dispatch_log_type = LogFile.log_type_mbb

        if self.log_version < REV2 or self.log_version == REV3:
            # Handle REV0/REV1/REV3 formats - collect and sort entries
            collected_entries = []
            read_pos = 0

            if self.log_version == REV3 and Gen2.is_paged_bms_format(self.entries):
                # The FST/Gen3 BMS page format - see
                # analysis/fst_page_aware_walker.md. A dedicated walker,
                # not the loop below: the marker this format carries at
                # every 128-byte page destroys some entries' 0xb2 header
                # entirely, which the normal resync-based loop (bounded by
                # a fixed entries_count budget, and blind to anything that
                # doesn't start with 0xb2) can never make visible no
                # matter how that loop is tuned.
                collected_entries = Gen2.collect_paged_bms_entries(
                    self.entries, logger, timezone_offset=self.timezone_offset,
                    verbosity_level=verbosity_level, log_type=dispatch_log_type)
            elif hasattr(self, 'entries_count'):
                for entry_num in range(self.entries_count):
                    try:
                        (length, entry_payload, unhandled) = Gen2.parse_entry(self.entries, read_pos,
                                                                              0,  # unhandled counter
                                                                              timezone_offset=self.timezone_offset,
                                                                              logger=logger, verbosity_level=verbosity_level,
                                                                              log_type=dispatch_log_type,
                                                                              rev3=(self.log_version == REV3))

                        # Extract timestamp for sorting
                        time_str = entry_payload.get('time', '0')
                        if time_str.isdigit():
                            sort_timestamp = int(time_str)
                        else:
                            try:
                                try:
                                    parsed_time = datetime.strptime(time_str, ZERO_TIME_FORMAT)
                                except ValueError:
                                    parsed_time = datetime.strptime(time_str, '%m/%d/%Y %H:%M:%S')
                                if parsed_time.year > 2030:
                                    sort_timestamp = 0
                                else:
                                    sort_timestamp = parsed_time.timestamp()
                            except:
                                sort_timestamp = 0

                        collected_entries.append((sort_timestamp, entry_payload, entry_num))
                        # parse_entry resyncs `address` forward to the next 0xB2
                        # and measures `length` from THERE, but returns only
                        # `length` -- the resynced address is dropped on the
                        # floor. Advancing `read_pos += length` therefore keeps
                        # the walk permanently behind by the resync distance, so
                        # it re-reads records it has already read and spends its
                        # fixed `entries_count` budget doing it.
                        # `.find` searches the buffer in place, without copying it.
                        _sync = self.entries.find(b'\xb2', read_pos)
                        if _sync < 0:
                            break
                        if length > 0:
                            read_pos = _sync + length
                        else:
                            # A delimiter with a zero length byte; step past it
                            # so the walk cannot freeze here.
                            _next = self.entries.find(b'\xb2', _sync + 1)
                            read_pos = _next if _next > read_pos else read_pos + 1
                    except UnescapeError as e:
                        # A damaged entry holding a 0xfe 0x00 pair. Skip this one
                        # entry and continue at the next one, the same step the
                        # walk takes after a decoded entry. The paged BMS walker
                        # skips such an entry the same way.
                        # BMS logs still end the walk here: in classic BMS logs
                        # that hold this pair, records past the damaged entry are
                        # frequently misframed.
                        if dispatch_log_type == LogFile.log_type_bms:
                            logger.warning(f'Error parsing entry {entry_num}: {e}')
                            break
                        _sync = self.entries.find(b'\xb2', read_pos)
                        logger.warning(f'Skipping entry {entry_num} at {_sync}: {e}')
                        read_pos = _sync + self.entries[_sync + 1]
                    except Exception as e:
                        logger.warning(f'Error parsing entry {entry_num}: {e}')
                        break

            # FST/Gen3 MBB telemetry: some fields depend on the firmware
            # revision each entry was written under, which needs the whole
            # file (header revision, 0x4E updates), so those entries are
            # decoded again once the walk is done. Not for BMS files, whose
            # header revision is a BMS firmware revision.
            if self.log_version == REV3 and dispatch_log_type != LogFile.log_type_bms \
                    and not Gen2.is_paged_bms_format(self.entries):
                Gen3TelemetryFirmware.redecode(collected_entries, self.header_info.get('Firmware rev.'))


            # Apply timestamp interpolation before sorting
            collected_entries = Gen2.interpolate_missing_timestamps(collected_entries, logger)

            # Apply time filtering if specified
            if start_time or end_time:
                collected_entries = self._filter_collected_entries(collected_entries, start_time, end_time)
                logger.info(f"Filtered to {len(collected_entries)} entries based on time range")

            # Sort by timestamp (newest first)
            collected_entries.sort(key=lambda x: x[0], reverse=True)

            # Process sorted entries into ProcessedLogEntry objects
            for line_num, (sort_timestamp, entry_payload, original_entry_num) in enumerate(collected_entries):
                message = entry_payload.get('event', '')
                conditions = entry_payload.get('conditions', '')
                log_level = entry_payload.get('log_level', 'INFO')

                # Check if message has already been processed by Gen2/Gen3 parsers
                existing_message_type = entry_payload.get('message_type')
                structured_data = entry_payload.get('structured_data')
                has_json_data = structured_data is not None

                # Message was already processed by Gen2/Gen3 parser - use as-is
                improved_message = message
                improved_conditions = conditions
                message_type = existing_message_type

                processed_entry = ProcessedLogEntry(
                    entry_number=original_entry_num + 1,
                    timestamp=entry_payload.get('time', ''),
                    sort_timestamp=sort_timestamp if sort_timestamp > 0 else None,
                    log_level=log_level,
                    event=improved_message,
                    conditions=improved_conditions if improved_conditions else "",
                    uninterpreted="",
                    structured_data=structured_data,
                    has_structured_data=has_json_data,
                    message_type=message_type,
                    original_timestamp=str(entry_payload.get('original_timestamp', ''))
                )
                processed_entries.append(processed_entry)

        else:
            # Handle REV2 (Gen3) format
            for line, entry_payload in enumerate(self.entries):
                try:
                    entry = Gen3.payload_to_entry(entry_payload, logger=logger, verbosity_level=verbosity_level)

                    # Gen3 parser already processed the message - use the results directly
                    improved_event = entry.event
                    improved_conditions = entry.conditions
                    log_level = entry.log_level
                    message_type = entry.message_type if entry.message_type else "unchanged"

                    # Parse structured data if available
                    structured_data = None
                    has_json_data = False
                    if improved_conditions and improved_conditions.startswith('{'):
                        try:
                            structured_data = json.loads(improved_conditions)
                            improved_conditions = None  # Remove redundant text version
                            has_json_data = True
                        except json.JSONDecodeError:
                            pass  # Keep as text if JSON parsing fails

                    processed_entry = ProcessedLogEntry(
                        entry_number=line + 1,
                        timestamp=entry.time.strftime(ZERO_TIME_FORMAT),
                        sort_timestamp=entry.time.timestamp(),
                        log_level=log_level,
                        event=improved_event,
                        conditions=improved_conditions if improved_conditions else "",
                        uninterpreted=entry.uninterpreted if entry.uninterpreted else "",
                        structured_data=structured_data,
                        has_structured_data=has_json_data,
                        message_type=message_type,
                        original_timestamp=str(int(entry.time.timestamp()))  # Use timestamp as original for Gen3
                    )
                    processed_entries.append(processed_entry)
                except Exception as e:
                    logger.warning(f'Error processing entry {line}: {e}')

        return processed_entries

    def _filter_collected_entries(self, collected_entries, start_time=None, end_time=None):
        """Filter collected entries by time range."""
        if not start_time and not end_time:
            return collected_entries

        filtered_entries = []
        for sort_timestamp, entry_payload, entry_num in collected_entries:
            # Parse entry timestamp
            time_str = entry_payload.get('time', '0')
            entry_time = self._parse_entry_timestamp(time_str)

            # Skip obviously invalid timestamps (year > 2030 or epoch)
            if entry_time.year > 2030 or entry_time.year == 1970:
                filtered_entries.append((sort_timestamp, entry_payload, entry_num))
                continue

            # Apply timezone to entry timestamp for comparison
            try:
                # Try to import timezone utilities
                try:
                    from src.zero_log_parser.utils import apply_timezone_to_datetime
                    entry_time_tz = apply_timezone_to_datetime(entry_time, None)  # Use system timezone
                except ImportError:
                    # Fallback - assume local timezone
                    entry_time_tz = entry_time.replace(tzinfo=timezone.utc).astimezone()
            except:
                # Last fallback - use naive datetime
                entry_time_tz = entry_time

            # Apply filters
            if start_time and entry_time_tz < start_time:
                continue
            if end_time and entry_time_tz > end_time:
                continue

            filtered_entries.append((sort_timestamp, entry_payload, entry_num))

        return filtered_entries

    def _filter_gen3_entries(self, collected_gen3_entries, start_time=None, end_time=None):
        """Filter Gen3 entries by time range."""
        if not start_time and not end_time:
            return collected_gen3_entries

        filtered_entries = []
        for timestamp, entry, line in collected_gen3_entries:
            # Convert timestamp to datetime object
            entry_time = datetime.fromtimestamp(timestamp)

            # Apply timezone for comparison
            try:
                # Try to import timezone utilities
                try:
                    from src.zero_log_parser.utils import apply_timezone_to_datetime
                    entry_time_tz = apply_timezone_to_datetime(entry_time, None)  # Use system timezone
                except ImportError:
                    # Fallback - assume local timezone
                    entry_time_tz = entry_time.replace(tzinfo=timezone.utc).astimezone()
            except:
                # Last fallback - use naive datetime
                entry_time_tz = entry_time

            # Apply filters
            if start_time and entry_time_tz < start_time:
                continue
            if end_time and entry_time_tz > end_time:
                continue

            filtered_entries.append((timestamp, entry, line))

        return filtered_entries

    def get_version_and_header(self, log: LogFile):
        logger = logger_for_input(self.log_file.file_path)
        sys_info = OrderedDict()
        log_version = REV0
        header_vin = None   # a VIN read from the file's own header, if any
        # JSON log_info values decoded here that the text header block has no
        # line for; emit_json_decoding copies them into log_info as given
        self.header_json_fields = OrderedDict()
        if len(sys_info) == 0 and (self.log_file.is_mbb() or self.log_file.is_unknown()):
            # Ring buffer format (2024+ firmware) files start directly with log
            # entries, so byte 0 == 0xb2 is a high-confidence, unconditional
            # signal on its own (no legacy-format file can match it: byte 0 of
            # a legacy file is always 'M' or 'B', the start of its "MBB\0"/
            # "BMS\0" magic). Check that first and independently of everything
            # else below.
            #
            # The \xa1\xa1\xa1\xa1-anywhere fallback below is NOT unconditional
            # like that: classic REV0/REV1 files are also almost always exactly
            # 262144 bytes, and they carry their own unrelated \xa1\xa1\xa1\xa1
            # fencepost near their own header (~offset 0x26, for their "first
            # run date" field), which index_of_sequence finds just as readily
            # as a genuine late-file ring-buffer marker. So try the classic
            # legacy layout FIRST here: a validated VIN at one of its three
            # known, narrow offsets is a much sharper positive signal than "a
            # 262144-byte file that contains this 4-byte sequence somewhere",
            # and only fall through to the ring-buffer fallback if none of the
            # three legacy offsets produce a VIN at all.
            #
            # Kept lazy (only called from inside the `and` chain below, never
            # for a raw()[0] == 0xb2 file) so a short ring-buffer file isn't
            # forced through 0x240/0x252/0x029 reads it may be too small for -
            # those offsets are only ever meaningful, and only ever safe to
            # read, on the classic 262144-byte layout this fallback targets.
            def _legacy_vin_present():
                v0 = log.unpack_str(0x240, count=17)  # v0 (Gen2)
                v1 = log.unpack_str(0x252, count=17)  # v1 (Gen2 2019+)
                v2 = log.unpack_str(0x029, count=17, encoding='latin_1')  # v2 (Gen3)
                return is_vin(v0) or is_vin(v1) or is_vin(v2)

            if log.raw()[0] == 0xb2 or (len(log.raw()) == 0x40000
                                         and log.index_of_sequence(b'\xa1\xa1\xa1\xa1')
                                         and not _legacy_vin_present()):
                # Ring buffer format detected
                log_version = REV3  # New revision for ring buffer format

                # Gen3 header fields: offsets from PR #17 (AtomicDog),
                # confirmed against 418 real Gen3/FST files in
                # analysis/atomicdog_gen3_test.md. VIN sits at 0x29 in 97%
                # of files and one byte later, at 0x2A, in a further 2.6%
                # - that report found no clean formula predicting which, so
                # both are tried in offset order rather than trusting one.
                # Model/Board id/Firmware rev./Firmware build all shift by
                # the same amount as VIN when it shifts (confirmed directly
                # for this implementation, not assumed - see
                # analysis/gen3_header_decode.md Task 0). Falls back to the
                # filename VIN exactly as before if neither offset
                # validates, so the one known file with no recoverable
                # header VIN at all (a 644-byte malformed capture) is
                # unaffected.
                gen3_vin = None
                gen3_vin_offset = None
                for candidate_offset in (0x29, 0x2A):
                    try:
                        candidate = log.unpack_str(candidate_offset, count=17)
                    except Exception:
                        continue
                    if is_valid_vin_checksum(candidate):
                        gen3_vin = candidate.upper()
                        gen3_vin_offset = candidate_offset
                        break

                # The VIN shown is settled at the end of this method (header,
                # else a check-digit-valid file name VIN, else Unknown).
                header_vin = gen3_vin
                sys_info['VIN'] = gen3_vin or 'Unknown'

                # Look for serial number - it's located 0x302 bytes after first run date header
                serial_found = False
                first_run_idx = log.index_of_sequence(b'\xa1\xa1\xa1\xa1')
                if first_run_idx:
                    serial_offset = first_run_idx + 0x302
                    try:
                        if serial_offset + 15 < len(log.raw()):
                            potential_serial = log.unpack_str(serial_offset, count=15).strip('\x00')
                            if potential_serial and len(potential_serial) >= 8 and potential_serial.isalnum():
                                sys_info['Serial number'] = potential_serial
                                serial_found = True
                    except:
                        pass

                # Fallback: search near section headers if pattern-based approach didn't work
                if not serial_found:
                    for search_offset in [0x3bd10, 0x3bd00, 0x3bd20]:
                        try:
                            if search_offset + 15 < len(log.raw()):
                                potential_serial = log.unpack_str(search_offset, count=15).strip('\x00')
                                if potential_serial and len(potential_serial) >= 8 and potential_serial.isalnum():
                                    sys_info['Serial number'] = potential_serial
                                    serial_found = True
                                    break
                        except:
                            pass

                if not serial_found:
                    sys_info['Serial number'] = 'Unknown'

                # Look for first run date
                first_run_idx = log.index_of_sequence(b'\xa1\xa1\xa1\xa1')
                if first_run_idx:
                    try:
                        sys_info['Initial date'] = log.unpack_str(first_run_idx + 4, count=20).strip('\x00')
                    except:
                        sys_info['Initial date'] = 'Unknown'
                else:
                    sys_info['Initial date'] = 'Unknown'

                # Model/Board id/Firmware rev./Firmware build: only readable
                # once a validating Gen3 VIN offset pins down which of the
                # two known byte-shifts this file uses (see above). Each
                # field degrades to 'Unknown' independently on its own read
                # failure or implausible content, rather than one bad field
                # taking the others down with it - a short/truncated file
                # can validate a VIN yet still be too short for a later
                # field to be in bounds.
                if gen3_vin_offset is not None:
                    shift = gen3_vin_offset - 0x29

                    try:
                        model = log.unpack_str(0x19 + shift, count=16).strip('\x00')
                        sys_info['Model'] = model if model and BinaryTools.is_printable(model) else 'Unknown'
                    except Exception:
                        sys_info['Model'] = 'Unknown'

                    try:
                        sys_info['Board rev.'] = log.unpack('uint8', 0x65 + shift)
                    except Exception:
                        sys_info['Board rev.'] = 'Unknown'

                    try:
                        sys_info['Firmware rev.'] = log.unpack('uint8', 0x67 + shift)
                    except Exception:
                        sys_info['Firmware rev.'] = 'Unknown'

                    try:
                        fw_build = log.unpack_str(0x6B + shift, count=32).strip('\x00')
                        sys_info['Firmware build'] = fw_build if fw_build and BinaryTools.is_printable(fw_build) else 'Unknown'
                    except Exception:
                        sys_info['Firmware build'] = 'Unknown'
                else:
                    # No validating VIN offset found (filename fallback case
                    # above) - none of these are safe to read at either
                    # candidate shift, so all four stay 'Unknown', matching
                    # this branch's behavior before this offsets were added.
                    sys_info['Model'] = 'Unknown'
                    sys_info['Firmware rev.'] = 'Unknown'
                    sys_info['Board rev.'] = 'Unknown'
                    sys_info['Firmware build'] = 'Unknown'

                # Prefer entry type 0xfb's own decode when it's available.
                # The fixed offsets above read raw file bytes directly,
                # with no concept of the entry-level byte-stuffing
                # (unescape_block) every real entry decoder in this parser
                # already accounts for; a literal 0xfe escape byte
                # anywhere in the entry before a target offset silently
                # shifts what gets read there, with no error and no
                # degrade-to-'Unknown' - confirmed on 7 real files where
                # this corrupted Board rev./Firmware rev. to 0/0.
                # Gen2.mbb_system_information() reads the same
                # already-unescaped payload parse_entry() builds for every
                # other decoder, so it isn't exposed to this at all -
                # reused directly here rather than duplicating its
                # unescaping and shift-search logic. Only attempted when
                # byte 0 is really 0xb2: that's the only case where entry
                # 1 sits at address 0 (confirmed empirically - the other
                # ring-buffer detection path, the 262144-byte
                # \xa1\xa1\xa1\xa1 fallback, never has a live 0xfb entry
                # findable this way). Falls back to the fixed-offset
                # values above unchanged if byte 0 isn't 0xb2, if the
                # entry there isn't really type 0xfb, or if
                # mbb_system_information() itself declines (a BMS-side or
                # unrecognized payload) - Firmware build is left as the
                # fixed-offset method computed it either way, since the
                # entry decoder doesn't read that field.
                if log.raw()[0] == 0xb2:
                    try:
                        raw = log.raw()
                        entry_length = raw[1]
                        unescaped = BinaryTools.unescape_block(raw[2:entry_length])
                        if len(unescaped) >= 6 and unescaped[0] == 0xfb:
                            fb_entry = Gen2.mbb_system_information(unescaped[5:])
                            fb_data = fb_entry.get('structured_data')
                            if fb_data:
                                header_vin = fb_data['vin']
                                sys_info['VIN'] = fb_data['vin']
                                sys_info['Model'] = fb_data['model']
                                sys_info['Board rev.'] = fb_data['board_rev']
                                sys_info['Firmware rev.'] = fb_data['firmware_rev']
                    except Exception:
                        pass

            else:
                # Legacy format - use original logic
                vin_v0 = log.unpack_str(0x240, count=17)  # v0 (Gen2)
                vin_v1 = log.unpack_str(0x252, count=17)  # v1 (Gen2 2019+)
                vin_v2 = log.unpack_str(0x029, count=17, encoding='latin_1')  # v2 (Gen3)
                if is_vin(vin_v0):
                    log_version = REV0
                    sys_info['Serial number'] = log.unpack_str(0x200, count=21)
                    sys_info['VIN'] = header_vin = vin_v0
                    sys_info['Firmware rev.'] = log.unpack('uint16', 0x27b)
                    sys_info['Board rev.'] = log.unpack('uint16', 0x27d)
                    model_offset = 0x27f
                elif is_vin(vin_v1):
                    log_version = REV1
                    sys_info['Serial number'] = log.unpack_str(0x210, count=13)
                    sys_info['VIN'] = header_vin = vin_v1
                    sys_info['Firmware rev.'] = log.unpack('uint16', 0x266)
                    # uint16 @ 0x268, directly after Firmware rev., mirroring
                    # REV0's own Firmware rev./Board rev. layout. Confirmed
                    # against 1,982 true-REV1 files: a closed set of 8
                    # values, 93%+ per-VIN stable - see
                    # analysis/rev1_board_rev.md and
                    # analysis/issue11_status.md section 0c.
                    try:
                        sys_info['Board rev.'] = log.unpack('uint16', 0x268)
                    except Exception:
                        sys_info['Board rev.'] = 'Unknown'
                    model_offset = 0x26B
                elif is_vin(vin_v2):
                    log_version = REV2
                    sys_info['Serial number'] = log.unpack_str(0x03C, count=13)
                    sys_info['VIN'] = header_vin = vin_v2
                    sys_info['Firmware rev.'] = log.unpack_str(0x06b, count=7)
                    sys_info['Board rev.'] = log.unpack_str(0x05C, count=8)
                    model_offset = 0x019
                else:
                    logger.warning("Unknown Log Format")
                    # Distinct sentinel, not REV0: none of the three legacy VIN
                    # offsets validated here, so this file isn't a confirmed
                    # REV0 log and shouldn't be indistinguishable from one
                    # (see analysis/issue11_status.md, section 0b).
                    log_version = REV_UNKNOWN
                    # No VIN-shaped value at any known offset; settled below.
                    sys_info['VIN'] = 'Unknown'
                    # Match REV3's pattern for fields we have no offset to read:
                    # explicitly 'Unknown', not simply absent from sys_info.
                    # Nothing downstream currently indexes these keys directly
                    # without a presence check (verified: the text emitter only
                    # iterates header_info.items(), the JSON emitter never reads
                    # header_info for these fields at all - see
                    # analysis/fix_rev3_detection.md - and the merge operators
                    # guard with `key not in ...` before indexing), so this is
                    # about consistent, honest output, not a crash fix.
                    sys_info['Serial number'] = 'Unknown'
                    sys_info['Firmware rev.'] = 'Unknown'
                    sys_info['Board rev.'] = 'Unknown'
                    model_offset = 0x27f

                name_vin = self.log_file.get_filename_vin()
                if header_vin is None:
                    logger.warning("VIN unreadable: %s", vin_v0)
                elif name_vin and header_vin != name_vin:
                    logger.warning("VIN mismatch: header:%s filename:%s", header_vin, name_vin)
                sys_info['Model'] = log.unpack_str(model_offset, count=3)
                sys_info['Initial date'] = log.unpack_str(0x2a, count=20)
        if len(sys_info) == 0 and (self.log_file.is_bms() or self.log_file.is_unknown()):
            # Ring buffer format (2024+ firmware) files start directly with
            # log entries, the same board-agnostic 0xb2 marker the MBB
            # branch above checks for. Checked here first, before byte 0x4
            # is read at all, so these files don't fall through into the
            # classic dispatch below and get read against offsets that
            # don't apply to them - see analysis/bms_serial_recovery.md
            # Part 2. Not a reuse of the MBB branch's REV3 handling above:
            # that branch's serial/date logic depends on locating an
            # \xa1\xa1\xa1\xa1 fencepost that analysis/bms_serial_recovery.md
            # Part 3 confirmed does not exist in these files, so this is
            # separate, BMS-specific handling.
            if log.raw()[0] == 0xb2:
                log_version = REV3  # Ring buffer format
                sys_info['Initial date'] = 'Unknown'

                # Board serial: three shapes are known in the corpus
                # (RKT-NNNNNNNN, SJNNNNZERNNNN, and a newer IMINNNNNNNNN
                # batch), and none are matched directly here. The field is
                # instead located by its null-byte boundaries - a printable
                # run of 4+ characters bounded by null bytes on both sides,
                # searched in the first 0x200 bytes where this header lives
                # (analysis/bms_serial_recovery.md Part 3). A shape-specific
                # regex tried during analysis silently mismatched two of the
                # three known shapes and missed the third entirely, so this
                # searches generically instead of assuming a shape - see
                # analysis/bms_serial_recovery_followup.md Task 1.
                header_bytes = log.raw()[:0x200]
                fst_bms = Gen2.is_fst_platform_file(log.raw()) and self.log_file.is_bms()
                board_match = re.search(rb'\x00{4,10}([\x21-\x7e]{4,20})\x00', header_bytes)
                if board_match:
                    board_offset = board_match.start(1)
                    sys_info['BMS serial number'] = board_match.group(1).decode('ascii', 'replace')

                    # Pack serial sits 16 bytes after the board serial's own
                    # start. A few files have it shifted one byte later than
                    # that; stripping leading nulls before the printability
                    # check recovers those too (same source, Task 1).
                    # Not on FST/Gen3 BMS: there that position is the header
                    # entry's BCBM id (shown as 'BCBM id' below), or the board
                    # part number when the header is one byte short.
                    if not fst_bms:
                        pack_field = bytes(header_bytes[board_offset + 16:board_offset + 32])
                        pack_str = pack_field.lstrip(b'\x00').split(b'\x00')[0].decode('ascii', 'replace')
                        if len(pack_str) >= 4 and BinaryTools.is_printable(pack_str):
                            sys_info['Pack serial number'] = pack_str
                        else:
                            sys_info['Pack serial number'] = 'Unknown'
                else:
                    sys_info['BMS serial number'] = 'Unknown'
                    if not fst_bms:
                        sys_info['Pack serial number'] = 'Unknown'

                # FST/Gen3 BMS: the header entry's own fields, read from the
                # un-escaped entry (Gen2.fst_bms_header_fields). Its serial
                # replaces the null-bounded search above when readable.
                fst_header = Gen2.fst_header_entry(log.raw())
                if fst_header is not None:
                    for key, value in Gen2.fst_bms_header_fields(fst_header):
                        sys_info[key] = value
                if fst_bms:
                    # FST/Gen3 BMS has no pack serial field
                    self.header_json_fields['pack_serial_number'] = None
                    for key, json_key in (('Module model', 'module_model'), ('BCBM id', 'bcbm_id'),
                                          ('Firmware part', 'firmware_part'), ('Firmware build', 'firmware_build')):
                        if key in sys_info:
                            self.header_json_fields[json_key] = sys_info[key]
            else:
                # Check for two log formats:
                log_version_code = log.unpack('uint8', 0x4)
                # The layout tag is c0 c0 c0 c0 at 0x300, not byte 0x4.
                # Byte 0x4 is a per-pack value: it is constant for a given
                # pack and follows the pack's age (0 of 869 distinct packs
                # show more than one value), so it is not a format revision.
                # Every classic BMS file with the tag has the REV1 layout
                # (board serial at 0x310, pack serial at 0x331): 1,495
                # unique files carry it, byte 0x4 = 0xde in 809, 0xca in
                # 399, 0xd4 in 285 and 0xe8 in 2. Before this check the
                # 0xca/0xd4/0xe8 files (686) fell through to the REV0
                # offsets and printed garbage. 0 of 598 0xb6 files carry
                # the tag.
                if log.raw()[0x300:0x304] == b'\xc0\xc0\xc0\xc0':
                    log_version = REV1
                elif log_version_code == 0xb6:
                    log_version = REV0
                elif log_version_code == 0xde:
                    log_version = REV1
                elif log_version_code == 0x79:
                    log_version = REV2
                else:
                    logger.warning("Unknown Log Format: %s", log_version_code)
                sys_info['Initial date'] = log.unpack_str(0x12, count=20)
                if log_version == REV0:
                    # Same idea as the REV1 shape gate below. REV0 board
                    # serials have the form YYYY_bms_xxxxxx_NNNNN, so the
                    # underscore is allowed here; pack serials never contain
                    # one. Anything else at these offsets is log text, binary
                    # or blank from a damaged or shifted header (33 unique
                    # files: 26 board and 28 pack values) and is shown as
                    # 'Unknown'. No serial-shaped value is affected.
                    board_serial = log.unpack_str(0x300, count=21)
                    pack_serial = log.unpack_str(0x320, count=8)
                    sys_info['BMS serial number'] = (
                        board_serial if re.fullmatch(r'[A-Za-z0-9_-]{4,}', board_serial) else 'Unknown')
                    sys_info['Pack serial number'] = (
                        pack_serial if re.fullmatch(r'[A-Za-z0-9-]{4,}', pack_serial) else 'Unknown')
                elif log_version == REV1:
                    # Board serial: REV1's header carries the same 16-byte
                    # binary block REV0 also has (a counter/pointer run, not
                    # text) immediately before the board-serial string, so
                    # the string itself sits at a fixed offset 0x10 later
                    # than REV0's (0x310, not 0x300) - confirmed directly,
                    # not assumed, and holds at full population scale: 802
                    # of 808 classic (non-ring-buffer) REV1 files (99.3%)
                    # read a plausible value there. Same two shapes already
                    # known from REV0 and the ring-buffer format
                    # (RKT-NNNNNNNN, SJNNNNZERNNNN/SJNNNZERNNNN) - an
                    # independent cross-check, not a new shape guessed at
                    # for this population. The 6 files (0.7%) that don't
                    # read plausibly here are real, distinct captures (not
                    # duplicates or corrupt files - each decodes near 100%
                    # known-type), but share one identical, non-text 96-byte
                    # block at this exact offset across otherwise-unrelated
                    # VINs; root cause not found, degrades to 'Unknown'
                    # rather than emit that block as a fake serial. One real
                    # file's own error-log section (normally at a later
                    # offset, 0x400 - size_classes.md) starts early enough to
                    # overwrite this field with a fragment of log text
                    # ("ed: 9570 mV") that is printable but not serial-shaped
                    # (a space and a colon; every real board serial found
                    # across the full population is alphanumeric plus an
                    # optional dash) - excluded by requiring that shape
                    # rather than plain printability, confirmed this rejects
                    # only that one file out of 807 real recoveries.
                    board_serial = log.unpack_str(0x310, count=21)
                    if re.fullmatch(r'[A-Za-z0-9-]{4,}', board_serial):
                        sys_info['BMS serial number'] = board_serial
                    else:
                        sys_info['BMS serial number'] = 'Unknown'
                    sys_info['Pack serial number'] = log.unpack_str(0x331, count=8)
                elif log_version == REV2:
                    sys_info['BMS serial number'] = log.unpack_str(0x038, count=13)
                    sys_info['Pack serial number'] = log.unpack_str(0x06c, count=7)
        elif self.log_file.is_unknown():
            sys_info['System info'] = 'unknown'
        self.vin_source = self.settle_vin(sys_info, header_vin)
        return log_version, sys_info

    def settle_vin(self, sys_info, header_vin):
        """Set sys_info['VIN'] by the VIN rule and return its source:
        'header' for the VIN in the file's own header, else 'filename' for a
        VIN in the file name that passes the check digit, else None with the
        VIN shown as Unknown. A header without a VIN field (BMS) gets a VIN
        line, placed first, only when the file name supplies one."""
        if header_vin:
            sys_info['VIN'] = header_vin
            return 'header'
        name_vin = self.log_file.get_filename_vin()
        if name_vin:
            had_vin = 'VIN' in sys_info
            sys_info['VIN'] = name_vin
            if not had_vin:
                sys_info.move_to_end('VIN', last=False)
            return 'filename'
        if 'VIN' in sys_info:
            sys_info['VIN'] = 'Unknown'
        return None

    def get_entries_and_counts(self, log: LogFile):
        logger = logger_for_input(log.file_path)
        raw_log = log.raw()
        if self.log_version == REV3:
            # Ring buffer format - entries start at beginning of file
            entries_header_idx = log.index_of_sequence(b'\xa2\xa2\xa2\xa2')
            if entries_header_idx is not None:
                entries_end = log.unpack('uint32', 0x4, offset=entries_header_idx)
                entries_start = log.unpack('uint32', 0x8, offset=entries_header_idx)
                claimed_entries_count = log.unpack('uint32', 0xc, offset=entries_header_idx)
                logger.info('Event log header found: start=0x%x, end=0x%x, count=%d',
                           entries_start, entries_end, claimed_entries_count)

                # For ring buffer, entries start at 0x0000 and wrap around
                if entries_start >= entries_end:
                    event_log = raw_log[entries_start:] + raw_log[0:entries_end]
                else:
                    event_log = raw_log[entries_start:entries_end]
            else:
                # Fallback: scan entire file for entries
                logger.warning("No event log header found, scanning entire file")
                event_log = raw_log
                claimed_entries_count = 0

            entries_count = event_log.count(b'\xb2')
            logger.info('%d entries found (%d claimed)', entries_count, claimed_entries_count)

        elif self.log_version < REV2:
            # handle missing header index
            entries_header_idx = log.index_of_sequence(b'\xa2\xa2\xa2\xa2')
            if entries_header_idx is not None:
                entries_end = log.unpack('uint32', 0x4, offset=entries_header_idx)
                entries_start = log.unpack('uint32', 0x8, offset=entries_header_idx)
                claimed_entries_count = log.unpack('uint32', 0xc, offset=entries_header_idx)
                entries_data_begin = entries_header_idx + 0x10
            else:
                entries_end = len(raw_log)
                entries_start = log.index_of_sequence(b'\xb2')
                entries_data_begin = entries_start
                claimed_entries_count = 0

            # Handle data wrapping across the upper bound of the ring buffer
            if entries_start >= entries_end:
                event_log = raw_log[entries_start:] + \
                            raw_log[entries_data_begin:entries_end]
            else:
                event_log = raw_log[entries_start:entries_end]

            # count entry headers
            entries_count = event_log.count(b'\xb2')

            logger.info('%d entries found (%d claimed)', entries_count, claimed_entries_count)
        elif self.log_version == REV2:
            entries_count, event_log = self.get_gen3_entries(log, raw_log)

        return entries_count, event_log

    def get_gen3_entries(self, log, raw_log):
        self.gen3_fencepost_byte0 = raw_log[0x0a]  # before log_type
        self.gen3_fencepost_byte2 = raw_log[0x0c]  # before log_type
        first_fencepost_re = re.compile(
            bytes([self.gen3_fencepost_byte0, ord('.'), self.gen3_fencepost_byte2]))
        match = re.search(first_fencepost_re, raw_log)
        if not match:
            raise ValueError()
        first_fencepost_value = match.group(0)[1]
        # chrg_fencepost = b'\xff\xff' + bytes('CHRG', encoding='utf8')
        # chrg_indexes = log.indexes_of_sequence(chrg_fencepost)
        # another_fencepost = b'\x80\x00\xa2\xa2\x01\x00'
        entries_end = len(raw_log)
        entries_count = 0
        event_log = []
        event_start = match.start(0)
        current_fencepost_value = first_fencepost_value
        current_fencepost = self.event_fencepost(current_fencepost_value)
        while event_start is not None and event_start < entries_end:
            next_event_start = log.index_of_sequence(current_fencepost, start=event_start + 1)
            if next_event_start is not None:
                event_start = next_event_start
            next_fencepost = self.next_event_fencepost(current_fencepost)
            event_end = log.index_of_sequence(next_fencepost, start=event_start + 1)
            while event_end is None or event_end - event_start > 256:
                next_fencepost = self.next_event_fencepost(next_fencepost)
                event_end = log.index_of_sequence(next_fencepost, start=event_start + 1)
                if next_fencepost == current_fencepost:
                    break
            event_payload = raw_log[event_start - 4:event_end - 4 if event_end else event_end]
            event_log.append(event_payload)
            entries_count += 1
            current_fencepost = next_fencepost
            if event_end is None or event_end >= entries_end:
                break
        return entries_count, event_log

    def event_fencepost(self, value):
        return bytes([self.gen3_fencepost_byte0, value, self.gen3_fencepost_byte2])

    def next_event_fencepost(self, previous_event_fencepost):
        previous_value = 0
        if isinstance(previous_event_fencepost, int):
            previous_value = previous_event_fencepost
        elif isinstance(previous_event_fencepost, bytes):
            previous_value = previous_event_fencepost[1]
        next_value = previous_value + 1
        # Wraparound that avoids certain other common byte sequences:
        if next_value == 0xfe:
            next_value = 0xff
        elif next_value == 0x00:
            next_value = 0x01
        if next_value > 0xff:
            next_value = 0x01
        return self.event_fencepost(next_value)

    header_divider = \
        '+--------+----------------------+--------------------------+----------------------------------\n'

    def has_official_output_reference(self):
        return self.log_version < REV2 or self.log_version == REV3

    def emit_tabular_decoding(self, output_file: str, out_format='tsv', logger=None, start_time=None, end_time=None, unnest=False):
        file_suffix = '.tsv' if out_format == 'tsv' else '.csv'
        tabular_output_file = output_file.replace('.txt', file_suffix, 1)
        field_sep = '\t' if out_format == 'tsv' else CSV_DELIMITER
        record_sep = os.linesep
        # Modify headers based on unnest option
        if unnest:
            headers = ['entry', 'timestamp', 'log_level', 'message', 'condition_key', 'condition_value', 'uninterpreted']
        else:
            headers = ['entry', 'timestamp', 'log_level', 'message', 'conditions', 'uninterpreted']

        if not logger:
            logger = logger_for_input(self.log_file.file_path)

        # Use cached processed entries with optional time filtering (OPTIMIZED)
        processed_entries = self._get_processed_entries(start_time, end_time)

        with open(tabular_output_file, 'w', encoding='utf-8') as output:
            def write_row(values):
                output.write(field_sep.join(values) + record_sep)

            write_row(headers)

            # Write processed entries
            for entry in processed_entries:
                if unnest and entry.structured_data:
                    # Unnest structured data into multiple rows
                    for key, value in entry.structured_data.items():
                        row_values = [
                            str(entry.entry_number),
                            entry.timestamp,
                            entry.log_level,
                            entry.event,
                            key,
                            # Not str(value): print_value_tabular() already
                            # documents that it renders None as an empty
                            # cell. Pre-stringifying here turned every
                            # None-valued field, including a marker-
                            # corrupted one (Gen2._withhold_marker_corrupted_fields)
                            # or one a decoder simply never applies to this
                            # entry (debug_message()'s SOC path,
                            # battery_status()'s precharge_percent outside
                            # its one applicable event), into the literal
                            # text "None" before print_value_tabular() ever
                            # saw it, defeating that documented contract.
                            value,
                            entry.uninterpreted
                        ]
                        write_row([print_value_tabular(x) for x in row_values])
                else:
                    # Standard single-row format
                    if unnest:
                        # For unnest format but no structured data, use empty key/value
                        row_values = [
                            str(entry.entry_number),
                            entry.timestamp,
                            entry.log_level,
                            entry.event,
                            '',  # condition_key
                            entry.conditions,  # condition_value (original conditions text)
                            entry.uninterpreted
                        ]
                    else:
                        # Use JSON-encoded structured data in conditions field if available
                        conditions_output = entry.conditions
                        if entry.structured_data:
                            conditions_output = json.dumps(entry.structured_data, separators=(',', ':'))

                        row_values = [
                            str(entry.entry_number),
                            entry.timestamp,
                            entry.log_level,
                            entry.event,
                            conditions_output,
                            entry.uninterpreted
                        ]
                    write_row([print_value_tabular(x) for x in row_values])

        logger_for_input(self.log_file.file_path).info('Saved to %s', tabular_output_file)

    def emit_json_decoding(self, output_file: str, logger=None, start_time=None, end_time=None):
        """Generate JSON output with structured log entries"""
        json_output_file = output_file.replace('.txt', '.json', 1)

        if not logger:
            logger = logger_for_input(self.log_file.file_path)

        # Use cached processed entries with optional time filtering (OPTIMIZED)
        processed_entries = self._get_processed_entries(start_time, end_time)

        # Prepare the JSON structure
        json_output = {
            'metadata': {
                'source_file': self.log_file.file_path,
                # LogFile.log_type, the same value the text output's title shows
                'log_type': self.log_file.log_type,
                'parser_version': f'zero-log-parser-{PARSER_VERSION}',
                'generated_at': datetime.now().isoformat(),
                'timezone': f'UTC{self.timezone_offset/3600:+.1f}' if self.timezone_offset else 'UTC+0.0',
                'total_entries': len(processed_entries)
            },
            # Same source the text output's header block prints
            # (self.header_info, from get_version_and_header); nothing ever
            # set self.vin etc., so the old getattr() reads were always
            # 'Unknown'. See analysis/json_emitter_fix.md.
            'log_info': {
                'vin': self.header_info.get('VIN', 'Unknown'),
                'serial_number': self.header_info.get('Serial number', 'Unknown'),
                'initial_date': self.header_info.get('Initial date', 'Unknown'),
                'model': self.header_info.get('Model', 'Unknown'),
                'firmware_rev': self.header_info.get('Firmware rev.', 'Unknown'),
                'board_rev': self.header_info.get('Board rev.', 'Unknown'),
                'bms_serial_number': self.header_info.get('BMS serial number', 'Unknown'),
                'pack_serial_number': self.header_info.get('Pack serial number', 'Unknown'),
                # 'header', 'filename' (a check-digit-valid VIN in the file name) or None
                'vin_source': getattr(self, 'vin_source', None),
            },
            'entries': []
        }
        # values the header decode set for JSON only (get_version_and_header)
        json_output['log_info'].update(getattr(self, 'header_json_fields', {}))

        # Convert processed entries to JSON format
        for entry in processed_entries:
            json_entry = {
                'entry_number': entry.entry_number,
                'timestamp': entry.timestamp,
                'sort_timestamp': entry.sort_timestamp,
                'log_level': entry.log_level,
                'event': entry.event,
                'conditions': entry.conditions if entry.conditions and not entry.structured_data else None,
                'uninterpreted': entry.uninterpreted if entry.uninterpreted else None,
                'is_structured_data': entry.has_structured_data,
                'message_type': entry.message_type
            }

            # Add structured data if available
            if entry.structured_data:
                json_entry['structured_data'] = entry.structured_data

            json_output['entries'].append(json_entry)

        # Write JSON output
        try:
            with open(json_output_file, 'w', encoding='utf-8') as f:
                json.dump(json_output, f, indent=2, ensure_ascii=False)
            logger.info('Saved to %s', json_output_file)
        except Exception as e:
            logger.error(f'Error writing JSON file {json_output_file}: {e}')
            raise

    @classmethod
    def output_line_number_field(cls, line: int):
        return ' {line:05d}'.format(line=line)

    @classmethod
    def output_time_field(cls, time: str):
        return '     {time:>19s}'.format(time=time)

    def emit_zero_compatible_decoding(self, output_file: str, logger=None, start_time=None, end_time=None):
        with codecs.open(output_file, 'wb', 'utf-8-sig') as f:
            logger = logger_for_input(self.log_file.file_path)

            def write_line(text=None):
                f.write(text + '\n' if text else '\n')

            write_line('Zero ' + self.log_file.log_type + ' log')
            write_line()

            for k, v in self.header_info.items():
                if k == 'VIN' and getattr(self, 'vin_source', None) == 'filename':
                    k = 'VIN (from filename)'
                write_line('{0:18} {1}'.format(k, v))

            # Add timezone information
            tz_hours = self.timezone_offset / 3600
            if tz_hours >= 0:
                tz_str = f'UTC+{tz_hours:.1f}'
            else:
                tz_str = f'UTC{tz_hours:.1f}'
            write_line('{0:18} {1}'.format('Timezone', tz_str))
            write_line()

            # Use the entries processed when the log was loaded. With a time range
            # the entries are collected again: _collect_and_process_entries keeps
            # undated entries in a time range, _get_processed_entries drops them.
            if self._processing_complete and not (start_time or end_time):
                processed_entries = self._get_processed_entries()
            else:
                processed_entries = self._collect_and_process_entries(logger, start_time, end_time)

            write_line('Printing {0} of {0} log entries..'.format(len(processed_entries)))
            write_line()
            write_line(' Entry    Time of Log            Level     Event                      Conditions')
            f.write(self.header_divider)

            # Track unknown entries for compatibility with original logic
            unknown_entries = 0
            unknown = []

            def format_structured_value(key, value):
                """Format one structured_data value for text output. Shared
                by format_structured_data below and by its own recursion into
                a list of nested dicts (e.g. charger_info's 'chargers'), so
                the raw_hex/corrupted-span convention applies at any depth
                without each decoder reimplementing it."""
                # The raw_hex key is this repo's one, newly-introduced name
                # for "bytes a decoder never attempted to interpret" (see
                # Gen2's undecoded_hex_display/mark_bytes_corrupted docstring
                # comment); matched by exact key name only; the older,
                # unrelated build_info_suffix_raw_hex field predates this
                # convention and is deliberately left alone.
                if key == 'raw_hex':
                    return Gen2.undecoded_hex_display(bytes.fromhex(value))
                if isinstance(value, list) and value and all(isinstance(v, dict) for v in value):
                    return '[' + '; '.join(format_structured_data(v) for v in value) + ']'
                if isinstance(value, str):
                    return value
                # Every check below is an unchanged substring match from the
                # original version of this function, preserved as-is,
                # including its pre-existing false-positive matches (e.g.
                # 'max_current_amps' or 'voltage_max' read 'ma' out of "max"
                # and render as milliamps on production today; not this
                # task's bug to fix, left alone so this change touches
                # nothing it wasn't asked to). The one exception is the
                # literal key 'marker', a new field introduced by the FST
                # decoders (Gen2.fst_entry_prefix) that the same 'ma'
                # substring would otherwise also catch. Likewise 'temp_flags'
                # (0x51-0x53), a bit field whose 'temp' would otherwise get a
                # temperature unit.
                key_lower = key.lower()
                if 'percent' in key_lower:
                    return f"{value}%"
                elif key != 'marker' and 'ma' in key_lower:  # Check mA before amps to avoid conflict
                    return f"{value}mA"
                elif 'amps' in key_lower or 'current' in key_lower:
                    return f"{value}A"
                elif 'mv' in key_lower:
                    return f"{value}mV"
                elif 'volts' in key_lower or 'voltage' in key_lower:
                    return f"{value}V"
                elif key != 'temp_flags' and ('celsius' in key_lower or 'temp' in key_lower):
                    return f"{value}°C"
                else:
                    return str(value)

            def format_structured_data(structured_data):
                """Format structured data as readable key-value pairs. A
                raw_hex field renders as a bracketed undecoded-hex tag with
                no separate label; bytes_corrupted/corrupted_byte_count
                (Gen2.mark_bytes_corrupted's real, machine-readable fields)
                collapse into one bracketed corruption tag instead of two
                key-value pairs; corrupted_fields
                (Gen2._withhold_marker_corrupted_fields) collapses into one
                bracketed corruption tag, in the same style, instead of one
                None-valued pair per withheld field. See Gen2's
                standing-convention comment above its undecoded_hex_display/
                corrupted_span_display/mark_bytes_corrupted/
                corrupted_fields_display definitions.

                A field whose value is None for any other reason (a handful
                of decoders emit one when their own source data does not
                apply to this specific entry, e.g. debug_message()'s SOC
                path when the message carries no current reading,
                battery_status()'s precharge_percent outside the one event
                it is meaningful for, or bms_discharge_level()'s mode when
                the byte does not match one of its three known bike states)
                is likewise omitted entirely, the same way a field a decoder
                simply never included would be, rather than printed as the
                literal text "None" or "NoneA"/"NoneV"/etc. once a unit
                suffix is appended. Recurses into nested dicts (e.g.
                charger_info's own chargers list) via format_structured_value,
                so this applies at any depth."""
                if not structured_data:
                    return ""

                corrupted_fields = structured_data.get('corrupted_fields') or []
                formatted_pairs = []
                for key, value in structured_data.items():
                    if key in ('bytes_corrupted', 'corrupted_byte_count', 'corrupted_fields'):
                        continue
                    if key in corrupted_fields:
                        continue
                    if value is None:
                        continue
                    if key == 'raw_hex':
                        formatted_pairs.append(format_structured_value(key, value))
                        continue
                    readable_key = key.replace('_', ' ').title()
                    formatted_pairs.append(f"{readable_key}: {format_structured_value(key, value)}")

                if structured_data.get('bytes_corrupted'):
                    formatted_pairs.append(
                        Gen2.corrupted_span_display(structured_data.get('corrupted_byte_count', 0)))
                if corrupted_fields:
                    formatted_pairs.append(Gen2.corrupted_fields_display(corrupted_fields))

                return ", ".join(formatted_pairs)

            # Output processed entries with zero-compatible formatting
            for entry in processed_entries:
                line_prefix = (self.output_line_number_field(entry.entry_number)
                               + self.output_time_field(entry.timestamp)
                               + f'  {entry.log_level:8}')

                # Determine what to show in conditions field
                conditions_display = ""
                if entry.structured_data:
                    # Format structured data as readable key-value pairs
                    conditions_display = format_structured_data(entry.structured_data)
                elif entry.conditions:
                    conditions_display = entry.conditions

                if conditions_display:
                    if '???' in conditions_display:
                        u = conditions_display[0]
                        unknown_entries += 1
                        if u not in unknown:
                            unknown.append(u)
                        conditions_display = '???'
                        write_line(
                            line_prefix + '   {message} {conditions}'.format(
                                message=entry.event, conditions=conditions_display))
                    else:
                        write_line(
                            line_prefix + '   {message:25}  {conditions}'.format(
                                message=entry.event, conditions=conditions_display))
                elif entry.uninterpreted:
                    # Handle Gen3 format with uninterpreted field
                    output_line = line_prefix + '   {event} [{uninterpreted}]'.format(
                        event=entry.event,
                        uninterpreted=entry.uninterpreted)
                    if re.match(r'\s+\[', output_line):
                        raise ValueError()
                    write_line(output_line)
                else:
                    write_line(line_prefix + '   {message}'.format(message=entry.event))

            write_line()

        # Log statistics (compatibility with original logic)
        if unknown:
            logger.info('%d unknown entries of types %s',
                        unknown_entries,
                        ', '.join(hex(ord(x)) for x in unknown))

        logger.info('Saved to %s', output_file)

    def _get_vin(self):
        """Get VIN from header info, handling various formats"""
        return self.header_info.get('VIN', 'Unknown')

    def _get_entry_key(self, entry_payload, entry_num):
        """Generate a unique key for entry deduplication based on timestamp, event type, and content"""
        timestamp = entry_payload.get('time', '0')
        event = entry_payload.get('event', '')
        conditions = entry_payload.get('conditions', '')

        # For entries with identical content, use entry number as tiebreaker
        return (timestamp, event, conditions, entry_num)

    def _merge_entries(self, other_log_data):
        """Merge entries from another LogData using cached ProcessedLogEntry objects with optimized deduplication."""
        # Use cached ProcessedLogEntry objects for efficient set-based deduplication
        self_entries = set(self._get_processed_entries())
        other_entries = set(other_log_data._get_processed_entries())

        # Efficient set-based merge with automatic deduplication using ProcessedLogEntry.__hash__ and __eq__
        merged_entries_set = self_entries | other_entries

        # Convert back to sorted list (newest first, matching existing behavior)
        merged_entries_list = sorted(merged_entries_set,
                                   key=lambda x: x.sort_timestamp if x.sort_timestamp and x.sort_timestamp > 0 else 0,
                                   reverse=True)

        # Store merged entries in the cache
        self._processed_entries = merged_entries_list
        self._processing_complete = True

        # Update entries count
        self.entries_count = len(merged_entries_list)

        # For backward compatibility, we need to maintain the original binary/payload format
        # This is a necessary trade-off for the optimization while maintaining compatibility
        if self.log_version < REV2 or self.log_version == REV3:
            # For Gen2 format, we keep the original entries format but note that it's now optimized
            # The actual data is in _processed_entries cache
            self.entries = b'OPTIMIZED_MERGE_DATA'  # Placeholder - actual data in _processed_entries
        else:
            # For Gen3 format, similar approach
            self.entries = ['OPTIMIZED_MERGE_DATA']  # Placeholder

        return len(merged_entries_list)

    def __add__(self, other):
        """Merge two LogData objects using the + operator"""
        if not isinstance(other, LogData):
            raise TypeError(f"Cannot merge LogData with {type(other).__name__}")

        # Check VIN compatibility
        self_vin = self._get_vin()
        other_vin = other._get_vin()

        if self_vin != 'Unknown' and other_vin != 'Unknown' and self_vin != other_vin:
            raise MismatchingVinError(self_vin, other_vin)

        # Create new merged LogData
        from copy import deepcopy
        merged = deepcopy(self)

        # Merge entries with duplicate removal using optimized ProcessedLogEntry approach
        merged._merge_entries(other)

        # Prefer non-Unknown VIN
        if merged._get_vin() == 'Unknown' and other_vin != 'Unknown':
            merged.header_info['VIN'] = other_vin

        # Merge other header info, preferring non-Unknown values
        for key, value in other.header_info.items():
            if key not in merged.header_info or merged.header_info[key] == 'Unknown':
                if value != 'Unknown':
                    merged.header_info[key] = value

        return merged

    def __iadd__(self, other):
        """Merge another LogData object into this one using the += operator"""
        if not isinstance(other, LogData):
            raise TypeError(f"Cannot merge LogData with {type(other).__name__}")

        # Check VIN compatibility
        self_vin = self._get_vin()
        other_vin = other._get_vin()

        if self_vin != 'Unknown' and other_vin != 'Unknown' and self_vin != other_vin:
            raise MismatchingVinError(self_vin, other_vin)

        # Merge entries with duplicate removal
        self.entries, self.entries_count = self._merge_entries(other.entries, other.entries_count)

        # Prefer non-Unknown VIN
        if self._get_vin() == 'Unknown' and other_vin != 'Unknown':
            self.header_info['VIN'] = other_vin

        # Merge other header info, preferring non-Unknown values
        for key, value in other.header_info.items():
            if key not in self.header_info or self.header_info[key] == 'Unknown':
                if value != 'Unknown':
                    self.header_info[key] = value

        return self

    def __radd__(self, other):
        """Support sum() and other right-hand addition operations"""
        if other == 0:  # sum() starts with 0
            return self
        return other.__add__(self)


def parse_log(bin_file: str, output_file: str, tz_code=None, verbosity_level=1, verbose=None, logger=None, output_format='txt', start_time=None, end_time=None, unnest=False):
    """
    Parse a Zero binary log file into a human readable text file
    """
    # Handle backward compatibility for verbose parameter
    if verbose is not None:
        verbosity_level = 2 if verbose else 1

    if not logger:
        logger = console_logger(bin_file, verbosity_level=verbosity_level)
    logger.info('Parsing %s', bin_file)

    timezone_offset = get_timezone_offset(tz_code)

    log = LogFile(bin_file)
    log_data = LogData(log, timezone_offset=timezone_offset, verbosity_level=verbosity_level)

    if output_format.lower() in ['csv', 'tsv']:
        # Generate CSV/TSV output
        log_data.emit_tabular_decoding(output_file, out_format=output_format.lower(), start_time=start_time, end_time=end_time, unnest=unnest)
    elif output_format.lower() == 'json':
        # Generate JSON output
        log_data.emit_json_decoding(output_file, start_time=start_time, end_time=end_time)
    elif output_format.lower() == 'txt':
        # Generate standard text output
        if log_data.has_official_output_reference():
            log_data.emit_zero_compatible_decoding(output_file, start_time=start_time, end_time=end_time)
        else:
            log_data.emit_tabular_decoding(output_file, start_time=start_time, end_time=end_time, unnest=unnest)
            log_data.emit_zero_compatible_decoding(output_file, start_time=start_time, end_time=end_time)
    else:
        # Default to text format for unknown formats
        if log_data.has_official_output_reference():
            log_data.emit_zero_compatible_decoding(output_file, start_time=start_time, end_time=end_time)
        else:
            log_data.emit_tabular_decoding(output_file, start_time=start_time, end_time=end_time, unnest=unnest)
            log_data.emit_zero_compatible_decoding(output_file, start_time=start_time, end_time=end_time)


def default_parsed_output_for(bin_file_path: str):
    return os.path.splitext(bin_file_path)[0] + '.txt'


def is_log_file_path(file_path: str):
    return file_path.endswith('.bin')


def console_logger(name: str, verbosity_level=1, verbose=None):
    # Handle backward compatibility for verbose parameter
    if verbose is not None:
        verbosity_level = 2 if verbose else 1

    # Map verbosity levels to logging levels
    level_map = {
        0: logging.ERROR,    # Quiet - only errors
        1: logging.INFO,     # Normal - info and above
        2: logging.DEBUG,    # Verbose - debug and above
        3: logging.DEBUG,    # Very verbose - same as verbose for logging
        4: logging.DEBUG     # Debug - same as verbose for logging
    }

    log_level = level_map.get(verbosity_level, logging.INFO)
    logger = logging.Logger(name, level=log_level)
    logger_formatter = logging.Formatter('%(asctime)s [%(name)s] [%(levelname)s] %(message)s')
    logger_handler = logging.StreamHandler()
    logger_handler.setFormatter(logger_formatter)
    logger.addHandler(logger_handler)
    return logger


def logger_for_input(bin_file):
    return logging.getLogger(bin_file)


def generate_merged_output_name(bin_files, output_format='txt'):
    """Generate a meaningful output filename for merged log files"""
    import os
    from datetime import datetime

    # Extract common elements from filenames
    basenames = [os.path.basename(f) for f in bin_files]

    # Try to find common VIN/serial pattern
    common_vin = None
    for name in basenames:
        if len(name) > 17 and name.startswith('538'):  # Zero VIN pattern
            vin_candidate = name[:17]
            if all(vin_candidate in other_name for other_name in basenames):
                common_vin = vin_candidate
                break

    # Create descriptive filename
    if common_vin:
        timestamp = datetime.now().strftime('%Y%m%d_%H%M')
        filename = f"{common_vin}_merged_{len(bin_files)}files_{timestamp}.{output_format}"
    else:
        timestamp = datetime.now().strftime('%Y%m%d_%H%M')
        filename = f"zero_logs_merged_{len(bin_files)}files_{timestamp}.{output_format}"

    return filename


def parse_multiple_logs(bin_files, output_file, tz_code=None, verbosity_level=1, verbose=None, logger=None, output_format='txt', start_time=None, end_time=None, unnest=False):
    """
    Parse multiple Zero binary log files and merge them intelligently

    Args:
        bin_files: List of binary log file paths
        output_file: Output filename for merged result
        tz_code: Timezone offset
        verbose: Enable verbose logging
        logger: Logger instance
        output_format: Output format (txt, csv, tsv, json)
    """
    # Handle backward compatibility for verbose parameter
    if verbose is not None:
        verbosity_level = 2 if verbose else 1

    if not logger:
        logger = console_logger(' + '.join(bin_files), verbosity_level=verbosity_level)

    logger.info('Multi-file parsing: %d files', len(bin_files))

    # Validate all files exist and are readable
    for bin_file in bin_files:
        if not os.path.exists(bin_file):
            raise FileNotFoundError(f"Log file not found: {bin_file}")
        if not is_log_file_path(bin_file):
            logger.warning(f"File may not be a valid log file: {bin_file}")

    merged_log_data = None
    successful_files = 0

    # Convert timezone offset to seconds
    timezone_offset = get_timezone_offset(tz_code)

    # Process each file and merge
    for i, bin_file in enumerate(bin_files):
        try:
            logger.info('[%d/%d] Processing %s', i+1, len(bin_files), bin_file)

            # Parse individual file to LogData
            log_file = LogFile(bin_file, logger=logger)
            log_data = LogData(log_file, timezone_offset=timezone_offset, verbosity_level=verbosity_level)

            if merged_log_data is None:
                # First file becomes the base
                merged_log_data = log_data
                successful_files = 1
                logger.info('Base log data: %s entries', len(log_data.entries) if hasattr(log_data, 'entries') else 'unknown')
            else:
                # Merge with existing data using LogData's smart merging
                try:
                    merged_log_data = merged_log_data + log_data
                    successful_files += 1
                    logger.info('Merged successfully. Total entries: %s',
                              len(merged_log_data.entries) if hasattr(merged_log_data, 'entries') else 'unknown')
                except MismatchingVinError as e:
                    logger.error('VIN mismatch: %s', e)
                    logger.error('Skipping file: %s', bin_file)
                    continue
                except Exception as e:
                    logger.error('Failed to merge %s: %s', bin_file, e)
                    logger.error('Skipping file: %s', bin_file)
                    continue

        except Exception as e:
            logger.error('Failed to process %s: %s', bin_file, e)
            continue

    if merged_log_data is None:
        raise RuntimeError("No files could be processed successfully")

    if successful_files < len(bin_files):
        logger.warning('Successfully merged %d out of %d files', successful_files, len(bin_files))
    else:
        logger.info('Successfully merged all %d files', successful_files)

    # Output merged result
    logger.info('Writing merged log to %s', output_file)

    if output_format.lower() in ['csv', 'tsv']:
        # Generate CSV/TSV output
        merged_log_data.emit_tabular_decoding(output_file, out_format=output_format.lower(), start_time=start_time, end_time=end_time, unnest=unnest)
    elif output_format.lower() == 'json':
        # Generate JSON output
        merged_log_data.emit_json_decoding(output_file, start_time=start_time, end_time=end_time)
    elif output_format.lower() == 'txt':
        # Generate standard text output
        if merged_log_data.has_official_output_reference():
            merged_log_data.emit_zero_compatible_decoding(output_file, start_time=start_time, end_time=end_time)
        else:
            merged_log_data.emit_tabular_decoding(output_file, start_time=start_time, end_time=end_time, unnest=unnest)
            merged_log_data.emit_zero_compatible_decoding(output_file, start_time=start_time, end_time=end_time)
    else:
        # Default to text format for unknown formats
        if merged_log_data.has_official_output_reference():
            merged_log_data.emit_zero_compatible_decoding(output_file, start_time=start_time, end_time=end_time)
        else:
            merged_log_data.emit_tabular_decoding(output_file, start_time=start_time, end_time=end_time, unnest=unnest)
            merged_log_data.emit_zero_compatible_decoding(output_file, start_time=start_time, end_time=end_time)

    logger.info('Multi-file parsing completed: %s', output_file)


def main():
    import argparse
    parser = argparse.ArgumentParser(
        description='Parse Zero Motorcycle binary log files. Supports single or multiple files with smart merging.',
        epilog='For interactive plotting, use: zero-plotting <input_files>')
    parser.add_argument('bin_files', nargs='+', help='Zero *.bin log file(s) to decode. Multiple files will be intelligently merged.')
    parser.add_argument('--timezone', help='Timezone offset in hours from UTC (e.g., -8 for PST, +1 for CET) or timezone name (e.g., "Europe/Berlin", "US/Pacific"). Defaults to local system timezone.')
    parser.add_argument('-o', '--output', help='decoded log filename (auto-generated if not specified)')
    parser.add_argument('-f', '--format', choices=['txt', 'csv', 'tsv', 'json'], default='txt',
                       help='Output format: txt (default), csv, tsv, or json')
    parser.add_argument('--unnest', action='store_true',
                       help='For CSV/TSV formats: expand structured data into separate rows with condition_key and condition_value columns')
    parser.add_argument('--start', help='Filter entries after this time (e.g., "June 2025", "2025-06-15", "last month")')
    parser.add_argument('--end', help='Filter entries before this time (e.g., "June 2025", "2025-06-15", "last month")')
    parser.add_argument('--start-end', help='Filter entries within this period (e.g., "June 2025" sets both start and end boundaries automatically)')
    parser.add_argument('-v', '--verbose', action='count', default=1, help='Increase verbosity level (-v, -vv, -vvv for levels 2, 3, 4)')
    parser.add_argument('-q', '--quiet', action='store_true', help='Quiet mode (verbosity level 0)')
    args = parser.parse_args()

    # Calculate verbosity level
    if args.quiet:
        verbosity_level = 0
    else:
        verbosity_level = args.verbose

    # Handle single vs multiple files
    bin_files = args.bin_files
    tz_code = args.timezone
    output_format = args.format

    # Parse time filtering parameters
    start_time = None
    end_time = None

    # Handle --start-end shorthand
    if args.start_end:
        if args.start or args.end:
            parser.error("--start-end cannot be used with --start or --end")
        try:
            # Try to import time parsing utilities
            try:
                from src.zero_log_parser.utils import parse_time_range
            except ImportError:
                # Fallback for standalone script usage
                def parse_time_range(time_str, tz_code):
                    # Simple fallback implementation
                    raise ValueError("Time filtering requires package installation")

            start_time, end_time = parse_time_range(args.start_end, tz_code)
        except Exception as e:
            parser.error(f"Invalid --start-end time specification: {e}")
    else:
        # Handle individual --start and --end parameters
        if args.start:
            try:
                try:
                    from src.zero_log_parser.utils import parse_time_filter_start
                except ImportError:
                    raise ValueError("Time filtering requires package installation")
                start_time = parse_time_filter_start(args.start, tz_code)
            except Exception as e:
                parser.error(f"Invalid --start time specification: {e}")

        if args.end:
            try:
                try:
                    from src.zero_log_parser.utils import parse_time_filter_end
                except ImportError:
                    raise ValueError("Time filtering requires package installation")
                end_time = parse_time_filter_end(args.end, tz_code)
            except Exception as e:
                parser.error(f"Invalid --end time specification: {e}")

    if len(bin_files) == 1:
        # Single file - use existing behavior
        bin_file = bin_files[0]
        output_file = args.output or default_parsed_output_for(bin_file)
        parse_log(bin_file, output_file, tz_code=tz_code, verbosity_level=verbosity_level, output_format=output_format,
                  start_time=start_time, end_time=end_time, unnest=args.unnest)
    else:
        # Multiple files - use new multi-file parsing
        output_file = args.output or generate_merged_output_name(bin_files, output_format)
        parse_multiple_logs(bin_files, output_file,
                            tz_code=tz_code, verbosity_level=verbosity_level, output_format=output_format,
                            start_time=start_time, end_time=end_time, unnest=args.unnest)


if __name__ == '__main__':
    main()
