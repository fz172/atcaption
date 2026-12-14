/// AF_UNIX JSONL IPC client for `atcaption-daemon` (REQUIREMENTS §7.1, P3.3).
///
/// Pure `dart:io` — zero pub.dev plugins with native code (§2 plugin policy).
library;

import 'dart:async';
import 'dart:convert';
import 'dart:io';

import 'contract.dart';

enum ConnectionStatus {
  connecting,
  connected,
  reconnecting,
  disconnected,
}

class ConnectionUpdate {
  const ConnectionUpdate(this.status, [this.detail = '']);

  final ConnectionStatus status;
  final String detail;

  bool get isConnected => status == ConnectionStatus.connected;

  @override
  bool operator ==(Object other) =>
      other is ConnectionUpdate && other.status == status && other.detail == detail;

  @override
  int get hashCode => Object.hash(status, detail);
}

/// Transport-agnostic IPC interface used by [CockpitController] and UI tests.
abstract class AtcaptionBackend {
  Stream<Event> get events;
  Stream<ConnectionUpdate> get connection;
  ConnectionUpdate get currentConnection;
  String get endpointLabel;

  Future<void> start();
  Future<bool> send(Command command);
  Future<void> dispose();
}

/// Resolve the daemon Unix socket path matching `atcaption_daemon.launch`:
/// 1. explicit [overridePath] or `--dart-define=ATCAPTION_SOCKET`
/// 2. `$XDG_RUNTIME_DIR/atcaption/daemon.sock`
/// 3. `/tmp/atcaption-$USER/daemon.sock`
String resolveSocketPath({
  String? overridePath,
  Map<String, String>? environment,
}) {
  const defined = String.fromEnvironment('ATCAPTION_SOCKET');
  final explicit = overridePath ?? defined;
  if (explicit.trim().isNotEmpty) {
    return explicit.trim();
  }
  final env = environment ?? Platform.environment;
  final xdg = env['XDG_RUNTIME_DIR'];
  if (xdg != null && xdg.trim().isNotEmpty) {
    final trimmed = xdg.endsWith('/') ? xdg.substring(0, xdg.length - 1) : xdg;
    return '$trimmed/atcaption/daemon.sock';
  }
  final user = env['USER'];
  final effectiveUser = (user != null && user.trim().isNotEmpty) ? user.trim() : 'dev';
  return '/tmp/atcaption-$effectiveUser/daemon.sock';
}

/// Persistent AF_UNIX JSONL client with exponential-backoff reconnect and
/// automatic `get_state` buffer restoration on every (re)connect.
class UnixSocketBackend implements AtcaptionBackend {
  UnixSocketBackend({
    String? socketPath,
    this.initialBackoff = const Duration(milliseconds: 250),
    this.maxBackoff = const Duration(seconds: 4),
    this.connectTimeout = const Duration(seconds: 3),
  }) : socketPath = socketPath ?? resolveSocketPath();

  final String socketPath;
  final Duration initialBackoff;
  final Duration maxBackoff;
  final Duration connectTimeout;

  final StreamController<Event> _eventsController = StreamController<Event>.broadcast();
  final StreamController<ConnectionUpdate> _connectionController =
      StreamController<ConnectionUpdate>.broadcast();

  ConnectionUpdate _currentConnection = const ConnectionUpdate(ConnectionStatus.disconnected);
  Socket? _socket;
  StreamSubscription<String>? _lineSub;
  Timer? _reconnectTimer;
  late Duration _backoff = initialBackoff;
  bool _started = false;
  bool _connecting = false;
  bool _hasConnectedBefore = false;
  bool _disposed = false;

  @override
  Stream<Event> get events => _eventsController.stream;

  @override
  Stream<ConnectionUpdate> get connection => _connectionController.stream;

  @override
  ConnectionUpdate get currentConnection => _currentConnection;

  @override
  String get endpointLabel => socketPath;

  @override
  Future<void> start() async {
    if (_disposed || _started) return;
    _started = true;
    await _connect();
  }

  @override
  Future<bool> send(Command command) async {
    final sock = _socket;
    if (_disposed || sock == null) return false;
    try {
      sock.add(utf8.encode('${encodeFrame(command)}\n'));
      return true;
    } on Object {
      return false;
    }
  }

  Future<void> _connect() async {
    if (_disposed || _connecting || _socket != null) return;
    _connecting = true;
    _emitConnection(
      ConnectionUpdate(
        _hasConnectedBefore ? ConnectionStatus.reconnecting : ConnectionStatus.connecting,
        socketPath,
      ),
    );
    try {
      final address = InternetAddress(socketPath, type: InternetAddressType.unix);
      final socket = await Socket.connect(address, 0, timeout: connectTimeout);
      if (_disposed) {
        socket.destroy();
        return;
      }
      _socket = socket;
      _backoff = initialBackoff;
      _hasConnectedBefore = true;
      _lineSub = utf8.decoder
          .bind(socket)
          .transform(const LineSplitter())
          .listen(
            _handleLine,
            onError: (Object err) => _handleDisconnect(socket, '$err'),
            onDone: () => _handleDisconnect(socket, 'connection closed'),
            cancelOnError: true,
          );
      _emitConnection(ConnectionUpdate(ConnectionStatus.connected, socketPath));
      await send(const GetState());
    } on Object catch (err) {
      _scheduleReconnect('$err');
    } finally {
      _connecting = false;
    }
  }

  void _handleLine(String line) {
    if (_disposed) return;
    final trimmed = line.trim();
    if (trimmed.isEmpty) return;
    try {
      final frame = decodeFrame(trimmed);
      if (frame is Event) {
        _eventsController.add(frame);
      }
    } on ContractError {
      // Ignore malformed/future frames without tearing down the live feed.
    }
  }

  void _handleDisconnect(Socket socket, String reason) {
    if (_socket != socket) return;
    _teardownSocket();
    if (!_disposed) {
      _scheduleReconnect(reason);
    }
  }

  void _teardownSocket() {
    unawaited(_lineSub?.cancel());
    _lineSub = null;
    final sock = _socket;
    _socket = null;
    if (sock != null) {
      try {
        sock.destroy();
      } on Object {
        // Ignore teardown errors on already-dead sockets.
      }
    }
  }

  void _scheduleReconnect(String reason) {
    if (_disposed) return;
    _reconnectTimer?.cancel();
    _emitConnection(
      ConnectionUpdate(
        _hasConnectedBefore ? ConnectionStatus.reconnecting : ConnectionStatus.connecting,
        reason,
      ),
    );
    final delay = _backoff;
    final doubledMs = _backoff.inMilliseconds * 2;
    _backoff = Duration(
      milliseconds: doubledMs > maxBackoff.inMilliseconds ? maxBackoff.inMilliseconds : doubledMs,
    );
    _reconnectTimer = Timer(delay, () {
      unawaited(_connect());
    });
  }

  void _emitConnection(ConnectionUpdate update) {
    if (_disposed || _currentConnection == update) return;
    _currentConnection = update;
    if (!_connectionController.isClosed) {
      _connectionController.add(update);
    }
  }

  @override
  Future<void> dispose() async {
    if (_disposed) return;
    _disposed = true;
    _reconnectTimer?.cancel();
    _reconnectTimer = null;
    _teardownSocket();
    _currentConnection = const ConnectionUpdate(ConnectionStatus.disconnected, 'disposed');
    if (!_connectionController.isClosed) {
      _connectionController.add(_currentConnection);
      await _connectionController.close();
    }
    if (!_eventsController.isClosed) {
      await _eventsController.close();
    }
  }
}
