/// Reactive state controller bridging [AtcaptionBackend] to the Flutter UI.
library;

import 'dart:async';
import 'dart:collection';

import 'package:flutter/foundation.dart';

import '../ipc/client.dart';
import '../ipc/contract.dart';
import '../theme/tokens.dart';
import '../ui/transcript_highlighter.dart';
import 'squelch_scale.dart';

/// Health of a monitored subsystem, derived from live daemon state.
///
/// [unknown] means "cannot verify right now" (daemon link down/connecting,
/// or no state received yet). The cockpit treats unverified as not-working
/// (fail-visible); the exact reason lives in the Settings → Diagnostics copy
/// ([CockpitController.audioStatusText] / [CockpitController.radioStatusText]).
enum SubsystemStatus { ok, down, unknown }

class AppSettings {
  const AppSettings({
    this.locationIdent,
    this.locationName,
    this.locationSource,
    this.gpsAvailable = false,
    this.gpsLat,
    this.gpsLon,
    this.radiusNm = CockpitTokens.radiusDefaultNm,
    this.callsign = '',
    this.squelch = squelchDefaultRms,
    this.loggingEnabled = true,
    this.audioDevice,
    this.fontSizePt = CockpitTokens.fontSizeDefault,
  });

  final String? locationIdent;
  final String? locationName;
  final String? locationSource; // 'gps' | 'manual' | null
  final bool gpsAvailable;
  final double? gpsLat;
  final double? gpsLon;
  final double radiusNm;
  final String callsign;
  final double squelch;
  final bool loggingEnabled;
  final String? audioDevice;
  final int fontSizePt;

  factory AppSettings.fromWireMap(Map<String, dynamic> map) {
    final rawLoc = map['location'];
    final loc = (rawLoc is String && rawLoc.trim().isNotEmpty)
        ? rawLoc.trim().toUpperCase()
        : null;

    final rawLocName = map['location_name'];
    final locName = (rawLocName is String && rawLocName.trim().isNotEmpty)
        ? rawLocName.trim()
        : null;

    final rawSrc = map['location_source'];
    final src = (rawSrc is String && rawSrc.trim().isNotEmpty)
        ? rawSrc.trim().toLowerCase()
        : null;

    final rawGpsAvail = map['gps_available'];
    final gpsAvailable = (rawGpsAvail is bool ? rawGpsAvail : false) || src == 'gps';

    final rawGpsLat = map['gps_lat'];
    final gpsLat = (rawGpsLat is num && rawGpsLat.isFinite) ? rawGpsLat.toDouble() : null;

    final rawGpsLon = map['gps_lon'];
    final gpsLon = (rawGpsLon is num && rawGpsLon.isFinite) ? rawGpsLon.toDouble() : null;

    final rawRadius = map['radius_nm'];
    final radius = (rawRadius is num && rawRadius.isFinite)
        ? rawRadius
            .toDouble()
            .clamp(CockpitTokens.radiusMinNm, CockpitTokens.radiusMaxNm)
            .toDouble()
        : CockpitTokens.radiusDefaultNm;

    final rawCallsign = map['callsign'];
    final cs = rawCallsign is String ? rawCallsign.trim().toUpperCase() : '';

    final rawSquelch = map['squelch'];
    final squelch = (rawSquelch is num && rawSquelch.isFinite)
        ? rawSquelch.toDouble().clamp(squelchMinRms, squelchMaxRms).toDouble()
        : squelchDefaultRms;

    final rawLogging = map['logging'];
    final logging = rawLogging is bool ? rawLogging : true;

    final rawAudio = map['audio_device'];
    final audio = (rawAudio is String && rawAudio.trim().isNotEmpty)
        ? rawAudio.trim()
        : null;

    final rawFont = map['font_size_pt'];
    final font = (rawFont is num && rawFont.isFinite)
        ? rawFont
            .round()
            .clamp(CockpitTokens.fontSizeMin, CockpitTokens.fontSizeMax)
        : CockpitTokens.fontSizeDefault;

    return AppSettings(
      locationIdent: loc,
      locationName: locName,
      locationSource: src,
      gpsAvailable: gpsAvailable,
      gpsLat: gpsLat,
      gpsLon: gpsLon,
      radiusNm: radius,
      callsign: cs,
      squelch: squelch,
      loggingEnabled: logging,
      audioDevice: audio,
      fontSizePt: font,
    );
  }

  AppSettings copyWith({
    String? locationIdent,
    bool clearLocationIdent = false,
    String? locationName,
    bool clearLocationName = false,
    String? locationSource,
    bool clearLocationSource = false,
    bool? gpsAvailable,
    double? gpsLat,
    double? gpsLon,
    double? radiusNm,
    String? callsign,
    double? squelch,
    bool? loggingEnabled,
    String? audioDevice,
    int? fontSizePt,
  }) {
    return AppSettings(
      locationIdent: clearLocationIdent ? null : (locationIdent ?? this.locationIdent),
      locationName: clearLocationName ? null : (locationName ?? this.locationName),
      locationSource: clearLocationSource ? null : (locationSource ?? this.locationSource),
      gpsAvailable: gpsAvailable ?? this.gpsAvailable,
      gpsLat: gpsLat ?? this.gpsLat,
      gpsLon: gpsLon ?? this.gpsLon,
      radiusNm: radiusNm ?? this.radiusNm,
      callsign: callsign ?? this.callsign,
      squelch: squelch ?? this.squelch,
      loggingEnabled: loggingEnabled ?? this.loggingEnabled,
      audioDevice: audioDevice ?? this.audioDevice,
      fontSizePt: fontSizePt ?? this.fontSizePt,
    );
  }
}

class TranscriptItem {
  const TranscriptItem({
    required this.id,
    required this.utcStart,
    required this.utcTime,
    required this.text,
    this.isOwnship = false,
    this.isStreaming = false,
    this.isWarning = false,
    this.droppedCount = 0,
    this.latencyMs,
  });

  final String id;
  final String utcStart;
  final String utcTime;
  final String text;
  final bool isOwnship;
  final bool isStreaming;
  final bool isWarning;
  final int droppedCount;
  final int? latencyMs;

  TranscriptItem copyWith({
    String? utcStart,
    String? utcTime,
    String? text,
    bool? isOwnship,
    bool? isStreaming,
    bool? isWarning,
    int? droppedCount,
    int? latencyMs,
  }) {
    return TranscriptItem(
      id: id,
      utcStart: utcStart ?? this.utcStart,
      utcTime: utcTime ?? this.utcTime,
      text: text ?? this.text,
      isOwnship: isOwnship ?? this.isOwnship,
      isStreaming: isStreaming ?? this.isStreaming,
      isWarning: isWarning ?? this.isWarning,
      droppedCount: droppedCount ?? this.droppedCount,
      latencyMs: latencyMs ?? this.latencyMs,
    );
  }
}

class DiagnosticEntry {
  const DiagnosticEntry({
    required this.utcTime,
    required this.level,
    required this.msg,
  });

  final String utcTime;
  final String level;
  final String msg;
}

class CommandResult {
  const CommandResult(this.ok, [this.error]);

  final bool ok;
  final String? error;
}

class CockpitController extends ChangeNotifier {
  CockpitController(
    this.backend, {
    this.maxMessages = 200,
    this.maxDiagnostics = 100,
    this.commandTimeout = const Duration(seconds: 5),
  }) {
    _connection = backend.currentConnection;
    _eventSub = backend.events.listen(_onEvent);
    _connSub = backend.connection.listen(_onConnection);
  }

  final AtcaptionBackend backend;
  final int maxMessages;
  final int maxDiagnostics;
  final Duration commandTimeout;

  static const String _fallbackLoadingId = '__rx_transcribing__';

  late final StreamSubscription<Event> _eventSub;
  late final StreamSubscription<ConnectionUpdate> _connSub;

  ConnectionUpdate _connection = const ConnectionUpdate(ConnectionStatus.connecting);
  String _rxState = 'listening';
  String _rxDetail = '';
  String _daemonVersion = '';
  AppSettings _settings = const AppSettings();
  int _queueDepth = 0;
  int _queueCapacity = 8;
  int _queueDropped = 0;
  bool _hasQueueTelemetry = false;
  bool _gdl90Available = false;
  HotwordSnapshot? _hotwords;
  int _gdl90TrafficCount = 0;
  int _warningSeq = 0;
  final List<TranscriptItem> _messages = <TranscriptItem>[];
  final List<DiagnosticEntry> _diagnostics = <DiagnosticEntry>[];
  final Map<String, Queue<Completer<CommandResult>>> _pendingAcks =
      <String, Queue<Completer<CommandResult>>>{};

  bool _disposed = false;

  ConnectionUpdate get connection => _connection;
  bool get isConnected => _connection.isConnected;
  String get rxState => _rxState;
  String get rxDetail => _rxDetail;
  bool get isPaused => _rxState == 'paused';
  bool get hasRxError => _rxState == 'error';
  String get daemonVersion => _daemonVersion;
  AppSettings get settings => _settings;
  int get queueDepth => _queueDepth;
  int get queueCapacity => _queueCapacity;
  int get queueRemaining => (_queueCapacity - _queueDepth).clamp(0, _queueCapacity);
  double get queueRemainingFraction =>
      _queueCapacity > 0 ? queueRemaining / _queueCapacity : 1.0;
  int get queueDropped => _queueDropped;
  bool get isBufferFull => _queueCapacity > 0 && _queueDepth >= _queueCapacity;
  bool get gdl90Available => _gdl90Available;
  int get gdl90TrafficCount => _gdl90TrafficCount;

  /// Effective hotword stack snapshot (§8) from the latest State; last-known
  /// value while the daemon link is down (same retention as settings).
  HotwordSnapshot? get hotwords => _hotwords;

  // -- subsystem status (header annunciators + Diagnostics copy) ------------

  /// Audio capture/transcription chain health.
  ///
  /// The daemon surfaces capture failures (ALSA device missing/busy/dead,
  /// stream errors) and STT failures as `rx: 'error'` with a detail string —
  /// that is the authoritative "audio not working" signal. Paused is a
  /// deliberate user state, not an audio fault, so it stays [ok].
  SubsystemStatus get audioStatus {
    if (!isConnected) return SubsystemStatus.unknown;
    return hasRxError ? SubsystemStatus.down : SubsystemStatus.ok;
  }

  /// GPS fix health. No fix is a designed degraded state (Manual Airport Code
  /// fallback, REQUIREMENTS §4) rather than an equipment fault — but on the Pi
  /// deployment Stratux supplies the fix, so losing it still merits a light.
  SubsystemStatus get gpsStatus {
    if (!isConnected) return SubsystemStatus.unknown;
    return _settings.gpsAvailable ? SubsystemStatus.ok : SubsystemStatus.down;
  }

  /// ADS-B feed (GDL 90 / Stratux) health — the daemon's own feed monitor
  /// (first packet received, then stale after `gdl90_stale_sec` of silence).
  SubsystemStatus get adsbStatus {
    if (!isConnected) return SubsystemStatus.unknown;
    return _gdl90Available ? SubsystemStatus.ok : SubsystemStatus.down;
  }

  String get gpsStatusText {
    switch (gpsStatus) {
      case SubsystemStatus.ok:
        return 'AVAILABLE';
      case SubsystemStatus.down:
        return 'UNAVAILABLE';
      case SubsystemStatus.unknown:
        return 'UNKNOWN — no daemon link';
    }
  }

  String get audioStatusText {
    switch (audioStatus) {
      case SubsystemStatus.ok:
        return 'OK';
      case SubsystemStatus.down:
        return rxDetail.isNotEmpty ? 'ERROR — $rxDetail' : 'ERROR';
      case SubsystemStatus.unknown:
        return 'UNKNOWN — no daemon link';
    }
  }

  String get adsbStatusText {
    switch (adsbStatus) {
      case SubsystemStatus.ok:
        return 'ONLINE ($gdl90TrafficCount nearby)';
      case SubsystemStatus.down:
        return 'NO SIGNAL';
      case SubsystemStatus.unknown:
        return 'UNKNOWN — no daemon link';
    }
  }
  List<TranscriptItem> get messages => List<TranscriptItem>.unmodifiable(_messages);
  List<DiagnosticEntry> get diagnostics => List<DiagnosticEntry>.unmodifiable(_diagnostics);

  Future<void> start() => backend.start();

  Future<void> refreshState() async {
    if (isConnected) {
      await backend.send(const GetState());
    }
  }

  // -- commands ---------------------------------------------------------------

  Future<CommandResult> togglePause() {
    return _sendWithAck(isPaused ? const Resume() : const Pause());
  }

  /// Immediate UI feedback during slider drag; call [commitFontSize] on release.
  void setFontSizeLive(int pt) {
    final clamped = pt.clamp(CockpitTokens.fontSizeMin, CockpitTokens.fontSizeMax);
    if (_settings.fontSizePt == clamped) return;
    _settings = _settings.copyWith(fontSizePt: clamped);
    notifyListeners();
  }

  Future<CommandResult> commitFontSize(int pt) async {
    final clamped = pt.clamp(CockpitTokens.fontSizeMin, CockpitTokens.fontSizeMax);
    _settings = _settings.copyWith(fontSizePt: clamped);
    notifyListeners();
    return _sendWithAck(SetFontSize(clamped), refreshState: true);
  }

  Future<CommandResult> setCallsign(String tail) {
    final cleaned = tail.trim().toUpperCase();
    return _sendWithAck(SetCallsign(cleaned), refreshState: true);
  }

  Future<CommandResult> setLocationIdent(String ident) {
    final cleaned = ident.trim().toUpperCase();
    return _sendWithAck(SetLocation.ident(cleaned), refreshState: true);
  }

  Future<CommandResult> setHotwordRadius(double nm) {
    final clamped =
        nm.clamp(CockpitTokens.radiusMinNm, CockpitTokens.radiusMaxNm).toDouble();
    return _sendWithAck(SetHotwordRadius(clamped), refreshState: true);
  }

  Future<CommandResult> setSquelch(double threshold) {
    final clamped = threshold.clamp(squelchMinRms, squelchMaxRms).toDouble();
    return _sendWithAck(SetSquelch(clamped), refreshState: true);
  }

  Future<CommandResult> setLogging(bool enabled) {
    return _sendWithAck(SetLogging(enabled), refreshState: true);
  }

  Future<CommandResult> _sendWithAck(
    Command command, {
    bool refreshState = false,
  }) async {
    final completer = Completer<CommandResult>();
    final queue = _pendingAcks.putIfAbsent(
      command.type,
      Queue<Completer<CommandResult>>.new,
    );
    queue.addLast(completer);

    final sent = await backend.send(command);
    if (!sent) {
      queue.remove(completer);
      return const CommandResult(false, 'Not connected to daemon');
    }

    try {
      final result = await completer.future.timeout(
        commandTimeout,
        onTimeout: () {
          queue.remove(completer);
          return const CommandResult(false, 'Timed out waiting for daemon');
        },
      );
      if (result.ok && refreshState && isConnected) {
        await backend.send(const GetState());
      }
      return result;
    } on Object catch (err) {
      queue.remove(completer);
      return CommandResult(false, '$err');
    }
  }

  // -- inbound events ---------------------------------------------------------

  void _onConnection(ConnectionUpdate update) {
    if (_disposed) return;
    _connection = update;
    if (!update.isConnected) {
      _failPendingAcks('Daemon connection lost');
    }
    notifyListeners();
  }

  void _onEvent(Event event) {
    if (_disposed) return;
    switch (event) {
      case StateSnapshot():
        _handleStateSnapshot(event);
      case TranscriptPartial():
        if (event.id != _fallbackLoadingId) {
          _messages.removeWhere((m) => m.id == _fallbackLoadingId);
        }
        _upsertMessage(
          TranscriptItem(
            id: event.id,
            utcStart: event.utcStart,
            utcTime: formatUtcTime(event.utcStart),
            text: event.text,
            isOwnship: event.isOwnship,
            isStreaming: true,
          ),
        );
      case TranscriptFinal():
        final finalText = event.text.trim();
        if (finalText.isEmpty) {
          final before = _messages.length;
          _messages.removeWhere((m) => m.id == event.id);
          if (_messages.length == before) {
            _messages.removeWhere((m) => m.id == _fallbackLoadingId);
          }
          break;
        }
        final finalItem = TranscriptItem(
          id: event.id,
          utcStart: event.utcStart,
          utcTime: formatUtcTime(event.utcStart),
          text: event.text,
          isOwnship: event.isOwnship,
          isStreaming: false,
          latencyMs: event.latencyMs,
        );
        final exactIdx = _messages.indexWhere((m) => m.id == event.id);
        if (exactIdx != -1) {
          _messages[exactIdx] = finalItem;
        } else {
          final fallbackIdx = _messages.indexWhere((m) => m.id == _fallbackLoadingId);
          if (fallbackIdx != -1) {
            _messages[fallbackIdx] = finalItem;
          } else {
            _upsertMessage(finalItem);
          }
        }
      case Status():
        _rxState = event.state;
        _rxDetail = event.detail;
        _applyQueueTelemetry(
          depth: event.queueDepth,
          capacity: event.queueCapacity,
          dropped: event.queueDropped,
        );
        if (event.state == 'transcribing') {
          _insertFallbackLoadingIfNeeded();
        } else if (event.state == 'listening' || event.state == 'error') {
          _messages.removeWhere((m) => m.isStreaming && m.text.trim().isEmpty);
        }
      case Diagnostics():
        _appendDiagnostic(event.level, event.msg);
        if (!_hasQueueTelemetry &&
            event.level == 'warn' &&
            event.msg.contains('dropped the oldest')) {
          _recordDropWarning(1);
        }
      case Ack():
        _resolveAck(event);
    }
    notifyListeners();
  }

  void _handleStateSnapshot(StateSnapshot snap) {
    _rxState = snap.rx;
    if (snap.rx != 'error') {
      _rxDetail = '';
    }
    _daemonVersion = snap.version;
    _settings = AppSettings.fromWireMap(snap.settings);

    // Clear stale streaming state only when the daemon is not actively
    // transcribing, so mid-call get_state refreshes (e.g. from Settings) keep
    // an active loading wave intact.
    if (snap.rx != 'transcribing') {
      _messages.removeWhere((m) => m.isStreaming && m.text.trim().isEmpty);
      for (var i = 0; i < _messages.length; i++) {
        if (_messages[i].isStreaming) {
          _messages[i] = _messages[i].copyWith(isStreaming: false);
        }
      }
    }

    for (final raw in snap.messages) {
      final id = raw['id'];
      final text = raw['text'];
      if (id is! String || id.isEmpty || text is! String) continue;
      final utcStart = (raw['utc_start'] is String) ? raw['utc_start'] as String : '';
      final isOwnship = raw['is_ownship'] is bool ? raw['is_ownship'] as bool : false;
      final latencyMs = raw['latency_ms'] is int ? raw['latency_ms'] as int : null;
      _upsertMessage(
        TranscriptItem(
          id: id,
          utcStart: utcStart,
          utcTime: formatUtcTime(utcStart),
          text: text,
          isOwnship: isOwnship,
          isStreaming: false,
          latencyMs: latencyMs,
        ),
      );
    }

    if (snap.rx == 'transcribing') {
      _insertFallbackLoadingIfNeeded();
    }
    _applyQueueTelemetry(
      depth: snap.queueDepth,
      capacity: snap.queueCapacity,
      dropped: snap.queueDropped,
    );
    if (snap.gdl90Available != null) {
      _gdl90Available = snap.gdl90Available!;
    }
    if (snap.gdl90TrafficCount != null && snap.gdl90TrafficCount! >= 0) {
      _gdl90TrafficCount = snap.gdl90TrafficCount!;
    }
    if (snap.hotwords != null) {
      _hotwords = snap.hotwords;
    }
  }

  void _applyQueueTelemetry({int? depth, int? capacity, int? dropped}) {
    if (capacity != null && capacity > 0) {
      _queueCapacity = capacity;
    }
    if (depth != null && depth >= 0) {
      _queueDepth = depth.clamp(0, _queueCapacity);
    }
    if (dropped != null && dropped >= 0) {
      _hasQueueTelemetry = true;
      if (dropped > _queueDropped) {
        _recordDropWarning(dropped - _queueDropped);
      } else if (dropped < _queueDropped && dropped > 0) {
        // Daemon restarted with a fresh counter.
        _recordDropWarning(dropped);
      }
      _queueDropped = dropped;
    }
  }

  void _recordDropWarning(int delta) {
    if (delta <= 0) return;
    final utc = _nowUtcIsoZ();
    final utcTime = formatUtcTime(utc);
    var insertIdx = _messages.length;
    if (insertIdx > 0 &&
        _messages[insertIdx - 1].isStreaming &&
        _messages[insertIdx - 1].text.trim().isEmpty) {
      insertIdx--;
    }
    if (insertIdx > 0 && _messages[insertIdx - 1].isWarning) {
      final prev = _messages[insertIdx - 1];
      final total = prev.droppedCount + delta;
      _messages[insertIdx - 1] = prev.copyWith(
        utcStart: utc,
        utcTime: utcTime,
        droppedCount: total,
        text: _formatDropWarningText(total),
      );
      return;
    }
    _messages.insert(
      insertIdx,
      TranscriptItem(
        id: '__drop_warn_${++_warningSeq}__',
        utcStart: utc,
        utcTime: utcTime,
        text: _formatDropWarningText(delta),
        isWarning: true,
        droppedCount: delta,
      ),
    );
    if (_messages.length > maxMessages) {
      _messages.removeRange(0, _messages.length - maxMessages);
    }
  }

  static String _formatDropWarningText(int droppedCount) {
    final noun = droppedCount == 1 ? 'utterance' : 'utterances';
    return 'Processing blocked — daemon buffer full, $droppedCount $noun dropped.';
  }

  static String _nowUtcIsoZ() {
    final now = DateTime.now().toUtc();
    String two(int v) => v.toString().padLeft(2, '0');
    return '${now.year}-${two(now.month)}-${two(now.day)}T'
        '${two(now.hour)}:${two(now.minute)}:${two(now.second)}Z';
  }

  void _insertFallbackLoadingIfNeeded() {
    if (_messages.any((m) => m.isStreaming)) return;
    final utc = _nowUtcIsoZ();
    _messages.add(
      TranscriptItem(
        id: _fallbackLoadingId,
        utcStart: utc,
        utcTime: formatUtcTime(utc),
        text: '',
        isStreaming: true,
      ),
    );
    if (_messages.length > maxMessages) {
      _messages.removeRange(0, _messages.length - maxMessages);
    }
  }

  void _upsertMessage(TranscriptItem item) {
    final existingIdx = _messages.indexWhere((m) => m.id == item.id);
    if (existingIdx != -1) {
      _messages[existingIdx] = item;
    } else {
      _messages.add(item);
      if (_messages.length > maxMessages) {
        _messages.removeRange(0, _messages.length - maxMessages);
      }
    }
  }

  void _appendDiagnostic(String level, String msg) {
    final now = DateTime.now().toUtc();
    String two(int v) => v.toString().padLeft(2, '0');
    final stamp = '${two(now.hour)}:${two(now.minute)}:${two(now.second)}Z';
    _diagnostics.insert(
      0,
      DiagnosticEntry(utcTime: stamp, level: level, msg: msg),
    );
    if (_diagnostics.length > maxDiagnostics) {
      _diagnostics.removeRange(maxDiagnostics, _diagnostics.length);
    }
  }

  void _resolveAck(Ack ack) {
    final queue = _pendingAcks[ack.cmd];
    if (queue == null || queue.isEmpty) return;
    final completer = queue.removeFirst();
    if (!completer.isCompleted) {
      completer.complete(CommandResult(ack.ok, ack.error));
    }
  }

  void _failPendingAcks(String reason) {
    for (final queue in _pendingAcks.values) {
      while (queue.isNotEmpty) {
        final c = queue.removeFirst();
        if (!c.isCompleted) {
          c.complete(CommandResult(false, reason));
        }
      }
    }
  }

  @override
  void dispose() {
    _disposed = true;
    _failPendingAcks('Controller disposed');
    unawaited(_eventSub.cancel());
    unawaited(_connSub.cancel());
    super.dispose();
  }
}
