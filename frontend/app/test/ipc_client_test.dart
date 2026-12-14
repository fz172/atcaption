import 'dart:convert';
import 'dart:io';

import 'package:flutter_test/flutter_test.dart';

import 'package:atcaption_ui/ipc/client.dart';
import 'package:atcaption_ui/ipc/contract.dart';

void main() {
  group('resolveSocketPath', () {
    test('uses explicit override first', () {
      expect(
        resolveSocketPath(
          overridePath: '/tmp/custom.sock',
          environment: {'XDG_RUNTIME_DIR': '/run/user/1000', 'USER': 'pilot'},
        ),
        '/tmp/custom.sock',
      );
    });

    test('uses XDG_RUNTIME_DIR when present', () {
      expect(
        resolveSocketPath(
          overridePath: '',
          environment: {'XDG_RUNTIME_DIR': '/run/user/1000/', 'USER': 'pilot'},
        ),
        '/run/user/1000/atcaption/daemon.sock',
      );
    });

    test('falls back to /tmp/atcaption-<user>/daemon.sock', () {
      expect(
        resolveSocketPath(
          overridePath: '',
          environment: {'USER': 'pilot'},
        ),
        '/tmp/atcaption-pilot/daemon.sock',
      );
    });
  });

  group('UnixSocketBackend', () {
    late Directory sockDir;
    late String sockPath;
    ServerSocket? server;
    final List<Socket> serverClients = [];

    setUp(() {
      // Keep socket path well under macOS 104-byte sun_path limit.
      sockDir = Directory('/tmp').createTempSync('atc-ui-');
      sockPath = '${sockDir.path}/d.sock';
    });

    tearDown(() async {
      for (final s in serverClients) {
        s.destroy();
      }
      serverClients.clear();
      await server?.close();
      server = null;
      if (sockDir.existsSync()) {
        sockDir.deleteSync(recursive: true);
      }
    });

    test('connects, requests get_state, streams events, and reconnects after restart',
        () async {
      final receivedCommands = <Command>[];
      var connectionNumber = 0;

      Future<void> startFakeDaemon({required List<Map<String, dynamic>> messages}) async {
        server = await ServerSocket.bind(
          InternetAddress(sockPath, type: InternetAddressType.unix),
          0,
        );
        server!.listen((Socket client) {
          connectionNumber++;
          final connId = connectionNumber;
          serverClients.add(client);
          utf8.decoder.bind(client).transform(const LineSplitter()).listen((line) {
            final frame = decodeFrame(line);
            if (frame is Command) {
              receivedCommands.add(frame);
              if (frame is GetState) {
                final snap = StateSnapshot(
                  rx: 'listening',
                  version: 'sha+$connId',
                  settings: {
                    'location': 'KPAO',
                    'location_source': 'manual',
                    'radius_nm': 50.0,
                    'callsign': 'N532SL',
                    'squelch': 0.02,
                    'logging': false,
                    'audio_device': 'hw:1,0',
                    'font_size_pt': 24,
                  },
                  messages: messages,
                );
                client.add(utf8.encode('${encodeFrame(snap)}\n'));
              } else if (frame is Pause) {
                client.add(utf8.encode('${encodeFrame(Ack(cmd: 'pause', ok: true))}\n'));
              }
            }
          });
        });
      }

      await startFakeDaemon(
        messages: [
          {
            'id': 'm1',
            'utc_start': '2026-12-13T12:00:00Z',
            'text': 'Skyhawk 412SP cleared for takeoff.',
            'is_ownship': false,
            'latency_ms': 120,
          },
        ],
      );

      final backend = UnixSocketBackend(
        socketPath: sockPath,
        initialBackoff: const Duration(milliseconds: 50),
        maxBackoff: const Duration(milliseconds: 150),
      );
      final events = <Event>[];
      final updates = <ConnectionUpdate>[];
      final evSub = backend.events.listen(events.add);
      final connSub = backend.connection.listen(updates.add);

      try {
        await backend.start();

        await Future<void>.delayed(const Duration(milliseconds: 120));
        expect(backend.currentConnection.status, ConnectionStatus.connected);
        expect(receivedCommands.whereType<GetState>().length, 1);
        expect(events.whereType<StateSnapshot>().length, 1);
        expect((events.first as StateSnapshot).version, 'sha+1');

        final sent = await backend.send(const Pause());
        expect(sent, isTrue);
        await Future<void>.delayed(const Duration(milliseconds: 80));
        expect(events.whereType<Ack>().any((a) => a.cmd == 'pause' && a.ok), isTrue);

        // Simulate daemon crash + socket cleanup + restart.
        for (final s in serverClients) {
          s.destroy();
        }
        serverClients.clear();
        await server!.close();
        server = null;
        final sockFile = File(sockPath);
        if (sockFile.existsSync()) {
          sockFile.deleteSync();
        }

        await Future<void>.delayed(const Duration(milliseconds: 100));
        expect(
          updates.any((u) => u.status == ConnectionStatus.reconnecting),
          isTrue,
        );

        await startFakeDaemon(
          messages: [
            {
              'id': 'm2',
              'utc_start': '2026-12-13T12:01:00Z',
              'text': 'N532SL, contact tower 118.6.',
              'is_ownship': true,
              'latency_ms': 95,
            },
          ],
        );

        // Wait for automatic reconnect + second get_state snapshot.
        final deadline = DateTime.now().add(const Duration(seconds: 3));
        while (events.whereType<StateSnapshot>().length < 2 &&
            DateTime.now().isBefore(deadline)) {
          await Future<void>.delayed(const Duration(milliseconds: 50));
        }

        expect(backend.currentConnection.status, ConnectionStatus.connected);
        final snaps = events.whereType<StateSnapshot>().toList();
        expect(snaps.length, 2);
        expect(snaps.last.version, 'sha+2');
        expect(snaps.last.messages.single['id'], 'm2');
      } finally {
        await evSub.cancel();
        await connSub.cancel();
        await backend.dispose();
      }
    });
  });
}
