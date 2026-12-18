/// ATCaption daemon↔UI IPC contract (REQUIREMENTS §7.1).
///
/// Dart mirror of the wire format defined in `frontend/ipc/contract.json`
/// (single source of truth) and implemented on the daemon side by
/// `frontend/daemon/src/atcaption_daemon/ipc/contract.py`. Both test suites
/// parse the same golden samples.
///
/// Wire format: AF_UNIX stream socket, newline-delimited JSON — one UTF-8
/// JSON object per line: `{"v": 1, "type": "<frame-type>", ...}`. Event and
/// command type spaces are disjoint. Encoders OMIT null-valued fields;
/// decoders treat a missing optional field as null.
///
/// NOTE: requires the Flutter project to be named `atcaption_ui`
/// (`flutter create . --project-name atcaption_ui`).
library;

import 'dart:convert';

/// Contract version implemented by this file. Receivers MUST reject frames
/// with any other version.
const int contractVersion = 1;

/// Valid `status.state` / `state.rx` values.
const Set<String> rxStates = {'listening', 'transcribing', 'paused', 'error'};

/// Valid `diagnostics.level` values.
const Set<String> diagLevels = {'info', 'warn', 'error'};

/// Daemon → UI frame types.
const Set<String> eventTypes = {
  'transcript.partial',
  'transcript.final',
  'status',
  'diagnostics',
  'state',
  'ack',
};

/// UI → daemon frame types.
const Set<String> commandTypes = {
  'set_location',
  'set_hotword_radius',
  'set_squelch',
  'set_callsign',
  'set_logging',
  'set_font_size',
  'pause',
  'resume',
  'get_state',
};

class ContractError implements Exception {
  ContractError(this.message);
  final String message;
  @override
  String toString() => 'ContractError: $message';
}

/// Base marker for anything encodable on the wire.
sealed class Frame {
  String get type;
  Map<String, dynamic> toJson();
}

/// Daemon → UI frame.
sealed class Event implements Frame {}

/// UI → daemon frame.
sealed class Command implements Frame {}

Map<String, dynamic> _envelope(String type, Map<String, dynamic> fields) {
  fields.removeWhere((k, v) => v == null); // null-omission convention
  return <String, dynamic>{'v': contractVersion, 'type': type, ...fields};
}

// ---------------------------------------------------------------------------
// events
// ---------------------------------------------------------------------------

/// In-progress text for the current transmission (updates in place).
class TranscriptPartial implements Event {
  TranscriptPartial({
    required this.id,
    required this.utcStart,
    required this.text,
    this.isOwnship = false,
  });

  @override
  final String type = 'transcript.partial';
  final String id;
  final String utcStart;
  final String text;
  final bool isOwnship;

  @override
  Map<String, dynamic> toJson() => _envelope(type, {
        'id': id,
        'utc_start': utcStart,
        'text': text,
        'is_ownship': isOwnship,
      });
}

/// Finalized message card; `latencyMs` is end-of-transmission → final.
class TranscriptFinal implements Event {
  TranscriptFinal({
    required this.id,
    required this.utcStart,
    required this.text,
    this.isOwnship = false,
    this.latencyMs,
  });

  @override
  final String type = 'transcript.final';
  final String id;
  final String utcStart;
  final String text;
  final bool isOwnship;
  final int? latencyMs;

  @override
  Map<String, dynamic> toJson() => _envelope(type, {
        'id': id,
        'utc_start': utcStart,
        'text': text,
        'is_ownship': isOwnship,
        'latency_ms': latencyMs,
      });
}

/// RX badge / daemon state changes.
class Status implements Event {
  Status({
    required this.state,
    this.detail = '',
    this.queueDepth,
    this.queueCapacity,
    this.queueDropped,
  });

  @override
  final String type = 'status';
  final String state;
  final String detail;
  final int? queueDepth;
  final int? queueCapacity;
  final int? queueDropped;

  @override
  Map<String, dynamic> toJson() => _envelope(type, {
        'state': state,
        'detail': detail,
        'queue_depth': queueDepth,
        'queue_capacity': queueCapacity,
        'queue_dropped': queueDropped,
      });
}

/// Device errors, clipping warnings, restart notices.
class Diagnostics implements Event {
  Diagnostics({required this.level, required this.msg});

  @override
  final String type = 'diagnostics';
  final String level;
  final String msg;

  @override
  Map<String, dynamic> toJson() => _envelope(type, {'level': level, 'msg': msg});
}

/// Snapshot for UI (re)connect: settings + recent message buffer (§10).
///
/// `messages` entries are shaped like `transcript.final` payloads.
/// The effective hotword stack snapshot carried on `state` (§8) — what the
/// Diagnostics tab renders, split into the two static config-file layers
/// (layers 1+2) and the location/user-driven dynamic layers (layer 3 airport
/// overlay + layer 4 ownship callsign).
class HotwordSnapshot {
  const HotwordSnapshot({
    this.version,
    this.boost,
    this.overlayId,
    this.staticAtc = const <String>[],
    this.staticAirlines = const <String>[],
    this.overlay = const <String>[],
    this.callsign,
  });

  final int? version;
  final double? boost;
  final String? overlayId;
  final List<String> staticAtc;
  final List<String> staticAirlines;
  final List<String> overlay;
  final String? callsign;

  int get staticCount => staticAtc.length + staticAirlines.length;
  int get dynamicCount => overlay.length + (callsign == null ? 0 : 1);

  Map<String, dynamic> toJson() {
    final fields = <String, dynamic>{
      'version': version,
      'boost': boost,
      'overlay_id': overlayId,
      'static_atc': staticAtc,
      'static_airlines': staticAirlines,
      'overlay': overlay,
      'callsign': callsign,
    };
    fields.removeWhere((k, v) => v == null); // null-omission convention
    return fields;
  }
}

/// Parses the optional `state.hotwords` payload into a [HotwordSnapshot];
/// throws [ContractError] on a malformed shape (mirrors the daemon validator).
HotwordSnapshot? _decodeHotwords(dynamic raw) {
  if (raw == null) return null;
  if (raw is! Map) {
    throw ContractError('state.hotwords must be an object');
  }
  final m = Map<String, dynamic>.from(raw);

  List<String> phrases(String key) {
    final v = m[key];
    if (v == null) return const <String>[];
    if (v is! List) {
      throw ContractError('state.hotwords.$key must be an array');
    }
    for (final item in v) {
      if (item is! String) {
        throw ContractError('state.hotwords.$key entries must be strings');
      }
    }
    return List<String>.from(v);
  }

  final version = m['version'];
  if (version != null && version is! int) {
    throw ContractError('state.hotwords.version must be an int');
  }
  final boost = m['boost'];
  if (boost != null && boost is! num) {
    throw ContractError('state.hotwords.boost must be a number');
  }
  final overlayId = m['overlay_id'];
  if (overlayId != null && overlayId is! String) {
    throw ContractError('state.hotwords.overlay_id must be a string');
  }
  final callsign = m['callsign'];
  if (callsign != null && callsign is! String) {
    throw ContractError('state.hotwords.callsign must be a string');
  }
  return HotwordSnapshot(
    version: version as int?,
    boost: (boost as num?)?.toDouble(),
    overlayId: overlayId as String?,
    staticAtc: phrases('static_atc'),
    staticAirlines: phrases('static_airlines'),
    overlay: phrases('overlay'),
    callsign: callsign as String?,
  );
}

class StateSnapshot implements Event {
  StateSnapshot({
    required this.rx,
    this.version = '',
    this.settings = const <String, dynamic>{},
    this.messages = const <Map<String, dynamic>>[],
    this.queueDepth,
    this.queueCapacity,
    this.queueDropped,
    this.gdl90Available,
    this.gdl90TrafficCount,
    this.hotwords,
  });

  @override
  final String type = 'state';
  final String rx;
  final String version;
  final Map<String, dynamic> settings;
  final List<Map<String, dynamic>> messages;
  final int? queueDepth;
  final int? queueCapacity;
  final int? queueDropped;
  final bool? gdl90Available;
  final int? gdl90TrafficCount;
  final HotwordSnapshot? hotwords;

  @override
  Map<String, dynamic> toJson() => _envelope(type, {
        'rx': rx,
        'version': version,
        'settings': settings,
        'messages': messages,
        'queue_depth': queueDepth,
        'queue_capacity': queueCapacity,
        'queue_dropped': queueDropped,
        'gdl90_available': gdl90Available,
        'gdl90_traffic_count': gdl90TrafficCount,
        'hotwords': hotwords?.toJson(),
      });
}

/// Confirmation that a command was applied.
class Ack implements Event {
  Ack({required this.cmd, this.ok = true, this.error});

  @override
  final String type = 'ack';
  final String cmd;
  final bool ok;
  final String? error;

  @override
  Map<String, dynamic> toJson() => _envelope(type, {'cmd': cmd, 'ok': ok, 'error': error});
}

// ---------------------------------------------------------------------------
// commands
// ---------------------------------------------------------------------------

/// Rebuild the airport hotword overlay (§8). Either an airport ident or
/// lat/lon — use the named constructors.
class SetLocation implements Command {
  SetLocation.ident(this.ident)
      : lat = null,
        lon = null;

  SetLocation.geo(this.lat, this.lon) : ident = null;

  @override
  final String type = 'set_location';
  final String? ident;
  final double? lat;
  final double? lon;

  @override
  Map<String, dynamic> toJson() => _envelope(type, {'ident': ident, 'lat': lat, 'lon': lon});
}

class SetHotwordRadius implements Command {
  SetHotwordRadius(this.nm);

  @override
  final String type = 'set_hotword_radius';
  final double nm;

  @override
  Map<String, dynamic> toJson() => _envelope(type, {'nm': nm});
}

class SetSquelch implements Command {
  SetSquelch(this.threshold);

  @override
  final String type = 'set_squelch';
  final double threshold;

  @override
  Map<String, dynamic> toJson() => _envelope(type, {'threshold': threshold});
}

class SetCallsign implements Command {
  SetCallsign(this.tail);

  @override
  final String type = 'set_callsign';
  final String tail;

  @override
  Map<String, dynamic> toJson() => _envelope(type, {'tail': tail});
}

class SetLogging implements Command {
  SetLogging(this.enabled);

  @override
  final String type = 'set_logging';
  final bool enabled;

  @override
  Map<String, dynamic> toJson() => _envelope(type, {'enabled': enabled});
}

class SetFontSize implements Command {
  SetFontSize(this.pt);

  @override
  final String type = 'set_font_size';
  final int pt;

  @override
  Map<String, dynamic> toJson() => _envelope(type, {'pt': pt});
}

class Pause implements Command {
  const Pause();

  @override
  final String type = 'pause';

  @override
  Map<String, dynamic> toJson() => _envelope(type, <String, dynamic>{});
}

class Resume implements Command {
  const Resume();

  @override
  final String type = 'resume';

  @override
  Map<String, dynamic> toJson() => _envelope(type, <String, dynamic>{});
}

class GetState implements Command {
  const GetState();

  @override
  final String type = 'get_state';

  @override
  Map<String, dynamic> toJson() => _envelope(type, <String, dynamic>{});
}

// ---------------------------------------------------------------------------
// encode / decode
// ---------------------------------------------------------------------------

/// Serialize one frame to a single JSONL line (no trailing newline).
String encodeFrame(Frame frame) => jsonEncode(frame.toJson());

/// Parse + validate one JSONL line into a typed frame.
///
/// Throws [ContractError] on any violation.
Frame decodeFrame(String line) {
  final trimmed = line.trim();
  if (trimmed.isEmpty) {
    throw ContractError('empty frame');
  }
  final Object? parsed;
  try {
    parsed = jsonDecode(trimmed);
  } on FormatException catch (e) {
    throw ContractError('not valid JSON: ${e.message}');
  }
  if (parsed is! Map<String, dynamic>) {
    throw ContractError('frame must be a JSON object');
  }
  final v = parsed['v'];
  if (v is! int || v != contractVersion) {
    throw ContractError('unsupported contract version $v (expected $contractVersion)');
  }
  final t = parsed['type'];
  if (t is! String) {
    throw ContractError("frame 'type' must be a string");
  }
  if (eventTypes.contains(t)) return _decodeEvent(t, parsed);
  if (commandTypes.contains(t)) return _decodeCommand(t, parsed);
  throw ContractError("unknown frame type '$t'");
}

Event _decodeEvent(String t, Map<String, dynamic> d) {
  switch (t) {
    case 'transcript.partial':
      return TranscriptPartial(
        id: _str(d, 'id', nonempty: true),
        utcStart: _utc(d, 'utc_start'),
        text: _str(d, 'text'),
        isOwnship: _bool(d, 'is_ownship'),
      );
    case 'transcript.final':
      return TranscriptFinal(
        id: _str(d, 'id', nonempty: true),
        utcStart: _utc(d, 'utc_start'),
        text: _str(d, 'text'),
        isOwnship: _bool(d, 'is_ownship'),
        latencyMs: _intOrNull(d, 'latency_ms'),
      );
    case 'status':
      final state = _str(d, 'state');
      if (!rxStates.contains(state)) {
        throw ContractError("status.state '$state' not in $rxStates");
      }
      final q = _decodeQueueFields(d, 'status');
      return Status(
        state: state,
        detail: _str(d, 'detail'),
        queueDepth: q.$1,
        queueCapacity: q.$2,
        queueDropped: q.$3,
      );
    case 'diagnostics':
      final level = _str(d, 'level');
      if (!diagLevels.contains(level)) {
        throw ContractError("diagnostics.level '$level' not in $diagLevels");
      }
      return Diagnostics(level: level, msg: _str(d, 'msg'));
    case 'state':
      final rx = _str(d, 'rx');
      if (!rxStates.contains(rx)) {
        throw ContractError("state.rx '$rx' not in $rxStates");
      }
      final q = _decodeQueueFields(d, 'state');
      final gdlAvail = _boolOrNull(d, 'gdl90_available');
      final gdlTraffic = _intOrNull(d, 'gdl90_traffic_count');
      if (gdlTraffic != null && gdlTraffic < 0) {
        throw ContractError('state.gdl90_traffic_count must be >= 0, got $gdlTraffic');
      }
      return StateSnapshot(
        rx: rx,
        version: _str(d, 'version'),
        settings: _dict(d, 'settings'),
        messages: _listOfDicts(d, 'messages'),
        queueDepth: q.$1,
        queueCapacity: q.$2,
        queueDropped: q.$3,
        gdl90Available: gdlAvail,
        gdl90TrafficCount: gdlTraffic,
        hotwords: _decodeHotwords(d['hotwords']),
      );
    case 'ack':
      final cmd = _str(d, 'cmd', nonempty: true);
      if (!commandTypes.contains(cmd)) {
        throw ContractError("ack.cmd '$cmd' is not a known command");
      }
      final err = d['error'];
      if (err != null && err is! String) {
        throw ContractError('ack.error must be a string or null');
      }
      return Ack(cmd: cmd, ok: _bool(d, 'ok'), error: err as String?);
  }
  throw ContractError("unknown event type '$t'"); // unreachable
}

(int?, int?, int?) _decodeQueueFields(Map<String, dynamic> d, String frameType) {
  final qd = _intOrNull(d, 'queue_depth');
  final qc = _intOrNull(d, 'queue_capacity');
  final qdr = _intOrNull(d, 'queue_dropped');
  if (qd != null && qd < 0) {
    throw ContractError('$frameType.queue_depth must be >= 0, got $qd');
  }
  if (qc != null && qc <= 0) {
    throw ContractError('$frameType.queue_capacity must be > 0, got $qc');
  }
  if (qdr != null && qdr < 0) {
    throw ContractError('$frameType.queue_dropped must be >= 0, got $qdr');
  }
  return (qd, qc, qdr);
}

Command _decodeCommand(String t, Map<String, dynamic> d) {
  switch (t) {
    case 'set_location':
      final hasIdent = d.containsKey('ident');
      final hasGeo = d.containsKey('lat') || d.containsKey('lon');
      if (hasIdent == hasGeo) {
        throw ContractError('set_location needs exactly one of: ident | (lat+lon)');
      }
      if (hasIdent) {
        return SetLocation.ident(_str(d, 'ident', nonempty: true));
      }
      final lat = _num(d, 'lat');
      final lon = _num(d, 'lon');
      if (lat < -90 || lat > 90 || lon < -180 || lon > 180) {
        throw ContractError('set_location coords out of range: ($lat, $lon)');
      }
      return SetLocation.geo(lat, lon);
    case 'set_hotword_radius':
      final nm = _num(d, 'nm');
      if (nm <= 0) {
        throw ContractError('set_hotword_radius.nm must be > 0, got $nm');
      }
      return SetHotwordRadius(nm);
    case 'set_squelch':
      final threshold = _num(d, 'threshold');
      if (threshold < 0) {
        throw ContractError('set_squelch.threshold must be >= 0, got $threshold');
      }
      return SetSquelch(threshold);
    case 'set_callsign':
      return SetCallsign(_str(d, 'tail', nonempty: true));
    case 'set_logging':
      return SetLogging(_bool(d, 'enabled'));
    case 'set_font_size':
      final pt = _int(d, 'pt');
      if (pt <= 0) {
        throw ContractError('set_font_size.pt must be > 0, got $pt');
      }
      return SetFontSize(pt);
    case 'pause':
      return const Pause();
    case 'resume':
      return const Resume();
    case 'get_state':
      return const GetState();
  }
  throw ContractError("unknown command type '$t'"); // unreachable
}

// -- field validation helpers (strict on known fields, lenient on extras) --

String _str(Map<String, dynamic> d, String name, {bool nonempty = false}) {
  if (!d.containsKey(name)) {
    throw ContractError("missing field '$name'");
  }
  final v = d[name];
  if (v is! String) {
    throw ContractError("field '$name' must be a string");
  }
  if (nonempty && v.trim().isEmpty) {
    throw ContractError("field '$name' must be non-empty");
  }
  return v;
}

bool _bool(Map<String, dynamic> d, String name) {
  if (!d.containsKey(name)) {
    throw ContractError("missing field '$name'");
  }
  final v = d[name];
  if (v is! bool) {
    throw ContractError("field '$name' must be a bool");
  }
  return v;
}

bool? _boolOrNull(Map<String, dynamic> d, String name) {
  if (!d.containsKey(name) || d[name] == null) return null;
  return _bool(d, name);
}

int _int(Map<String, dynamic> d, String name) {
  if (!d.containsKey(name)) {
    throw ContractError("missing field '$name'");
  }
  final v = d[name];
  if (v is! int) {
    throw ContractError("field '$name' must be an int");
  }
  return v;
}

int? _intOrNull(Map<String, dynamic> d, String name) {
  if (!d.containsKey(name) || d[name] == null) return null;
  return _int(d, name);
}

double _num(Map<String, dynamic> d, String name) {
  if (!d.containsKey(name)) {
    throw ContractError("missing field '$name'");
  }
  final v = d[name];
  if (v is! num) {
    throw ContractError("field '$name' must be a number");
  }
  final out = v.toDouble();
  if (!out.isFinite) {
    throw ContractError("field '$name' must be finite");
  }
  return out;
}

String _utc(Map<String, dynamic> d, String name) {
  final v = _str(d, name, nonempty: true);
  if (!v.endsWith('Z')) {
    throw ContractError("field '$name' must be UTC with 'Z' suffix, got '$v'");
  }
  if (DateTime.tryParse(v) == null) {
    throw ContractError("field '$name' is not valid ISO-8601: '$v'");
  }
  return v;
}

Map<String, dynamic> _dict(Map<String, dynamic> d, String name) {
  if (!d.containsKey(name)) {
    throw ContractError("missing field '$name'");
  }
  final v = d[name];
  if (v is! Map<String, dynamic>) {
    throw ContractError("field '$name' must be an object");
  }
  return Map<String, dynamic>.of(v);
}

List<Map<String, dynamic>> _listOfDicts(Map<String, dynamic> d, String name) {
  if (!d.containsKey(name)) {
    throw ContractError("missing field '$name'");
  }
  final v = d[name];
  if (v is! List) {
    throw ContractError("field '$name' must be an array");
  }
  return List<Map<String, dynamic>>.from(
    v.map((e) {
      if (e is! Map<String, dynamic>) {
        throw ContractError("field '$name' entries must be objects");
      }
      return Map<String, dynamic>.of(e);
    }),
  );
}
