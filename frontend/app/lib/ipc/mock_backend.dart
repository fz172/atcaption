/// Standalone mock backend for UI-only dev (`--dart-define=ATCAPTION_MOCK=true`).
///
/// Replays the cockpit calls from `frontend/ui/sample_code.dart` and implements
/// all §7.1 contract commands in memory.
library;

import 'dart:async';

import '../state/squelch_scale.dart';
import '../theme/tokens.dart';
import 'client.dart';
import 'contract.dart';

class MockBackend implements AtcaptionBackend {
  MockBackend({
    this.tickInterval = const Duration(seconds: 6),
    this.partialDelay = const Duration(milliseconds: 1200),
  });

  final Duration tickInterval;
  final Duration partialDelay;

  final StreamController<Event> _events = StreamController<Event>.broadcast();
  final StreamController<ConnectionUpdate> _connection =
      StreamController<ConnectionUpdate>.broadcast();

  ConnectionUpdate _conn = const ConnectionUpdate(ConnectionStatus.disconnected);
  Timer? _simTimer;
  Timer? _finalizeTimer;
  int _simStep = 0;
  int _nextId = 100;
  bool _paused = false;
  bool _disposed = false;

  String _location = 'KPAO';
  String _locationName = 'Palo Alto Airport';

  static const Map<String, ({String ident, String name})> _mockAirports = {
    'KPAO': (ident: 'KPAO', name: 'Palo Alto Airport'),
    'PAO': (ident: 'KPAO', name: 'Palo Alto Airport'),
    'KE16': (ident: 'KE16', name: 'San Martin Airport'),
    'E16': (ident: 'KE16', name: 'San Martin Airport'),
    'KSQL': (ident: 'KSQL', name: 'San Carlos Airport'),
    'SQL': (ident: 'KSQL', name: 'San Carlos Airport'),
    'KSFO': (ident: 'KSFO', name: 'San Francisco International Airport'),
    'SFO': (ident: 'KSFO', name: 'San Francisco International Airport'),
    'KMRY': (ident: 'KMRY', name: 'Monterey Regional Airport'),
    'MRY': (ident: 'KMRY', name: 'Monterey Regional Airport'),
    'KSJC': (ident: 'KSJC', name: 'Norman Y. Mineta San Jose International Airport'),
    'SJC': (ident: 'KSJC', name: 'Norman Y. Mineta San Jose International Airport'),
  };
  double _radiusNm = CockpitTokens.radiusDefaultNm;
  String _callsign = 'N532SL';
  double _squelch = squelchDefaultRms;
  bool _logging = true;
  int _fontSizePt = CockpitTokens.fontSizeDefault;

  late final List<Map<String, dynamic>> _messages = [
    {
      'id': 'mock0001',
      'utc_start': '2026-12-13T18:41:12Z',
      'text': 'San Martin Traffic, Skyhawk 412SP turning left base Runway 32, San Martin.',
      'is_ownship': false,
      'latency_ms': 190,
    },
    {
      'id': 'mock0002',
      'utc_start': '2026-12-13T18:41:48Z',
      'text':
          'NorCal Approach, Sling N532SL, 4,500 climbing 6,500, request flight following to Monterey.',
      'is_ownship': true,
      'latency_ms': 240,
    },
    {
      'id': 'mock0003',
      'utc_start': '2026-12-13T18:42:05Z',
      'text': 'Sling N532SL, NorCal Approach, squawk 4521 and ident, altimeter 30.12.',
      'is_ownship': true,
      'latency_ms': 210,
    },
    {
      'id': 'mock0004',
      'utc_start': '2026-12-13T18:42:19Z',
      'text': 'Squawk 4521, ident, 30.12, N532SL.',
      'is_ownship': true,
      'latency_ms': 160,
    },
  ];

  static const List<String> _simTexts = [
    'N532SL, radar contact 4 miles south of San Martin, fly heading 210, maintain VFR at or below 6,500.',
    'San Martin Traffic, RV-7 842KM entering left downwind Runway 32, San Martin.',
    'Sling N532SL, traffic 1 o’clock, 5 miles, southbound, altitude indicates 5,500, Cessna.',
    'Looking for traffic, Sling N532SL.',
    'N532SL, contact NorCal Approach on 127.15, good day.',
  ];

  @override
  Stream<Event> get events => _events.stream;

  @override
  Stream<ConnectionUpdate> get connection => _connection.stream;

  @override
  ConnectionUpdate get currentConnection => _conn;

  @override
  String get endpointLabel => 'mock://in-memory';

  @override
  Future<void> start() async {
    if (_disposed) return;
    _conn = const ConnectionUpdate(ConnectionStatus.connected, 'mock://in-memory');
    _connection.add(_conn);
    _events.add(_buildState());
    _simTimer = Timer.periodic(tickInterval, (_) => _emitSimulatedCall());
  }

  void _emitSimulatedCall() {
    if (_disposed || _paused) return;
    final text = _simTexts[_simStep % _simTexts.length];
    _simStep++;
    final id = 'mock${_nextId++}';
    final utc = _nowUtcZ();
    final isOwnship = _callsign.isNotEmpty && text.toUpperCase().contains(_callsign.toUpperCase());

    _events.add(TranscriptPartial(id: id, utcStart: utc, text: '', isOwnship: false));
    _events.add(Status(state: 'transcribing', detail: 'mock stream'));

    _finalizeTimer?.cancel();
    _finalizeTimer = Timer(partialDelay, () {
      if (_disposed) return;
      final finalMap = <String, dynamic>{
        'id': id,
        'utc_start': utc,
        'text': text,
        'is_ownship': isOwnship,
        'latency_ms': 245,
      };
      _messages.add(finalMap);
      if (_messages.length > 50) {
        _messages.removeAt(0);
      }
      _events.add(
        TranscriptFinal(
          id: id,
          utcStart: utc,
          text: text,
          isOwnship: isOwnship,
          latencyMs: 245,
        ),
      );
      if (!_paused) {
        _events.add(Status(state: 'listening', detail: 'mock:ready'));
      }
    });
  }

  StateSnapshot _buildState() {
    return StateSnapshot(
      rx: _paused ? 'paused' : 'listening',
      version: 'mock+model-v9',
      settings: {
        'location': _location,
        'location_name': _locationName,
        'location_source': 'manual',
        'gps_available': true,
        'gps_lat': 37.4619,
        'gps_lon': -122.1062,
        'radius_nm': _radiusNm,
        'callsign': _callsign.isEmpty ? null : _callsign,
        'squelch': _squelch,
        'logging': _logging,
        'audio_device': 'mock:loopback',
        'font_size_pt': _fontSizePt,
      },
      messages: List<Map<String, dynamic>>.from(_messages),
      // Healthy demo state: the standalone mock shows a live radio feed so the
      // header annunciators demo their OK state (no daemon → no real feed).
      gdl90Available: true,
      gdl90TrafficCount: 4,
      hotwords: HotwordSnapshot(
        version: 2,
        boost: 2.0,
        overlayId: 'mock0verl0ad',
        staticAtc: <String>['roger', 'wilco', 'maintain two seven zero'],
        staticAirlines: <String>['Cessna 172', 'Boeing 737'],
        overlay: <String>['Palo Alto Airport', 'San Carlos Airport'],
        callsign: _callsign.isEmpty ? null : _callsign,
      ),
    );
  }

  @override
  Future<bool> send(Command command) async {
    if (_disposed) return false;
    switch (command) {
      case GetState():
        _events.add(_buildState());
      case Pause():
        _paused = true;
        _finalizeTimer?.cancel();
        _events.add(Status(state: 'paused', detail: ''));
        _events.add(Ack(cmd: command.type));
      case Resume():
        _paused = false;
        _events.add(Status(state: 'listening', detail: 'mock:ready'));
        _events.add(Ack(cmd: command.type));
      case SetFontSize(:final pt):
        _fontSizePt = pt.clamp(CockpitTokens.fontSizeMin, CockpitTokens.fontSizeMax);
        _events.add(Ack(cmd: command.type));
      case SetHotwordRadius(:final nm):
        _radiusNm = nm.clamp(CockpitTokens.radiusMinNm, CockpitTokens.radiusMaxNm);
        _events.add(Ack(cmd: command.type));
      case SetSquelch(:final threshold):
        _squelch = threshold.clamp(0.0005, 1.0);
        _events.add(Ack(cmd: command.type));
      case SetLogging(:final enabled):
        _logging = enabled;
        _events.add(
          Diagnostics(
            level: 'info',
            msg: enabled ? 'diagnostic recording ON (mock)' : 'diagnostic recording OFF',
          ),
        );
        _events.add(Ack(cmd: command.type));
      case SetCallsign(:final tail):
        final cleaned = tail.trim().toUpperCase();
        if (cleaned.isEmpty || cleaned.length > 16 || !RegExp(r'^[A-Z0-9][A-Z0-9\- ]*$').hasMatch(cleaned)) {
          _events.add(
            Ack(
              cmd: command.type,
              ok: false,
              error: "invalid callsign '$tail' (1-16 chars: A-Z, 0-9, dash, space)",
            ),
          );
        } else {
          _callsign = cleaned;
          _events.add(Ack(cmd: command.type));
        }
      case SetLocation(:final ident):
        final code = (ident ?? '').trim().toUpperCase();
        final match = _mockAirports[code];
        if (code.length < 3 || code.length > 8 || code == 'KXYZ' || code == 'BAD') {
          _events.add(
            Ack(
              cmd: command.type,
              ok: false,
              error: "airport ident '$code' not found in index",
            ),
          );
        } else {
          if (match != null) {
            _location = match.ident;
            _locationName = match.name;
          } else {
            _location = code.length == 3 ? 'K$code' : code;
            _locationName = '$_location Airport';
          }
          _events.add(
            Diagnostics(
              level: 'info',
              msg: 'hotword overlay rebuilt around $_location (${_radiusNm.round()} nm)',
            ),
          );
          _events.add(Ack(cmd: command.type));
        }
    }
    return true;
  }

  @override
  Future<void> dispose() async {
    if (_disposed) return;
    _disposed = true;
    _simTimer?.cancel();
    _finalizeTimer?.cancel();
    await _events.close();
    await _connection.close();
  }
}

String _nowUtcZ() {
  final now = DateTime.now().toUtc();
  String two(int v) => v.toString().padLeft(2, '0');
  return '${now.year}-${two(now.month)}-${two(now.day)}T${two(now.hour)}:${two(now.minute)}:${two(now.second)}Z';
}
