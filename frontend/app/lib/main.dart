/// ATCaption Cockpit UI entrypoint (REQUIREMENTS §2–§4, §7, P3).
library;

import 'dart:async';

import 'package:flutter/material.dart';
import 'package:flutter/services.dart';

import 'ipc/client.dart';
import 'ipc/mock_backend.dart';
import 'state/cockpit_controller.dart';
import 'theme/tokens.dart';
import 'ui/cockpit_screen.dart';

Future<void> main() async {
  WidgetsFlutterBinding.ensureInitialized();
  await SystemChrome.setPreferredOrientations([
    DeviceOrientation.landscapeLeft,
    DeviceOrientation.landscapeRight,
  ]);
  await SystemChrome.setEnabledSystemUIMode(SystemUiMode.immersiveSticky);

  const useMock = bool.fromEnvironment('ATCAPTION_MOCK', defaultValue: false);
  final AtcaptionBackend backend =
      useMock ? MockBackend() : UnixSocketBackend(socketPath: resolveSocketPath());

  runApp(ATCaptionApp(backend: backend));
}

class ATCaptionApp extends StatefulWidget {
  const ATCaptionApp({
    super.key,
    required this.backend,
    this.ownsBackend = true,
  });

  final AtcaptionBackend backend;
  final bool ownsBackend;

  @override
  State<ATCaptionApp> createState() => _ATCaptionAppState();
}

class _ATCaptionAppState extends State<ATCaptionApp> {
  late CockpitController _controller;

  @override
  void initState() {
    super.initState();
    _controller = CockpitController(widget.backend);
    unawaited(_controller.start());
  }

  @override
  void didUpdateWidget(covariant ATCaptionApp oldWidget) {
    super.didUpdateWidget(oldWidget);
    if (oldWidget.backend != widget.backend) {
      _controller.dispose();
      if (oldWidget.ownsBackend) {
        unawaited(oldWidget.backend.dispose());
      }
      _controller = CockpitController(widget.backend);
      unawaited(_controller.start());
    }
  }

  @override
  void dispose() {
    _controller.dispose();
    if (widget.ownsBackend) {
      unawaited(widget.backend.dispose());
    }
    super.dispose();
  }

  @override
  Widget build(BuildContext context) {
    return MaterialApp(
      title: 'ATCaption by fanfly.dev',
      debugShowCheckedModeBanner: false,
      theme: buildCockpitTheme(),
      home: CockpitScreen(controller: _controller),
    );
  }
}
