import 'dart:async';
import 'package:flutter/material.dart';

void main() {
  runApp(const ATCaptionApp());
}

class ATCaptionApp extends StatelessWidget {
  const ATCaptionApp({super.key});

  @override
  Widget build(BuildContext context) {
    return MaterialApp(
      title: 'ATCaption by fanfly.dev',
      debugShowCheckedModeBanner: false,
      theme: ThemeData(
        brightness: Brightness.dark,
        scaffoldBackgroundColor: const Color(0xFF0A0E17),
        fontFamily: 'Roboto',
        colorScheme: const ColorScheme.dark(
          primary: Color(0xFF38BDF8),
          secondary: Color(0xFFF59E0B),
          surface: Color(0xFF131A26),
        ),
      ),
      home: const CockpitScreen(),
    );
  }
}

class TranscriptMessage {
  final String utcTime;
  final String text;
  final bool isOwnShip;
  final bool isStreaming;

  const TranscriptMessage({
    required this.utcTime,
    required this.text,
    this.isOwnShip = false,
    this.isStreaming = false,
  });

  TranscriptMessage copyWith({
    String? utcTime,
    String? text,
    bool? isOwnShip,
    bool? isStreaming,
  }) {
    return TranscriptMessage(
      utcTime: utcTime ?? this.utcTime,
      text: text ?? this.text,
      isOwnShip: isOwnShip ?? this.isOwnShip,
      isStreaming: isStreaming ?? this.isStreaming,
    );
  }
}

class CockpitScreen extends StatefulWidget {
  const CockpitScreen({super.key});

  @override
  State<CockpitScreen> createState() => _CockpitScreenState();
}

class _CockpitScreenState extends State<CockpitScreen> {
  final ScrollController _scrollController = ScrollController();

  bool _isPaused = false;
  double _fontSize = 24.0;
  String _callsign = 'N532SL';
  bool _autoScroll = true;
  bool _nightRedMode = false;
  double _brightness = 1.0;

  Timer? _simulationTimer;
  int _simStep = 0;

  late List<TranscriptMessage> _messages;

  // Simulated incoming cockpit radio calls for visual preview
  final List<TranscriptMessage> _simulatedQueue = const [
    TranscriptMessage(
      utcTime: '18:43:10Z',
      text: 'San Martin Traffic, RV-7 842KM entering left downwind Runway 32, San Martin.',
      isOwnShip: false,
    ),
    TranscriptMessage(
      utcTime: '18:43:34Z',
      text: 'Sling N532SL, traffic 1 o’clock, 5 miles, southbound, altitude indicates 5,500, Cessna.',
      isOwnShip: true,
    ),
    TranscriptMessage(
      utcTime: '18:43:46Z',
      text: 'Looking for traffic, Sling N532SL.',
      isOwnShip: true,
    ),
    TranscriptMessage(
      utcTime: '18:44:15Z',
      text: 'N532SL, contact NorCal Approach on 127.15, good day.',
      isOwnShip: true,
    ),
  ];

  @override
  void initState() {
    super.initState();
    _messages = [
      const TranscriptMessage(
        utcTime: '18:41:12Z',
        text: 'San Martin Traffic, Skyhawk 412SP turning left base Runway 32, San Martin.',
      ),
      const TranscriptMessage(
        utcTime: '18:41:48Z',
        text: 'NorCal Approach, Sling N532SL, 4,500 climbing 6,500, request flight following to Monterey.',
        isOwnShip: true,
      ),
      const TranscriptMessage(
        utcTime: '18:42:05Z',
        text: 'Sling N532SL, NorCal Approach, squawk 4521 and ident, altimeter 30.12.',
        isOwnShip: true,
      ),
      const TranscriptMessage(
        utcTime: '18:42:19Z',
        text: 'Squawk 4521, ident, 30.12, N532SL.',
        isOwnShip: true,
      ),
      const TranscriptMessage(
        utcTime: '18:42:44Z',
        text: 'N532SL, radar contact 4 miles south of San Martin, fly heading 210, maintain VFR at or below 6,500.',
        isOwnShip: true,
        isStreaming: true,
      ),
    ];

    // Simulate periodic live radio transmissions in the UI mock
    _simulationTimer = Timer.periodic(const Duration(seconds: 6), (_) {
      if (_isPaused || !mounted) return;
      setState(() {
        // Finalize previous streaming message
        for (int i = 0; i < _messages.length; i++) {
          if (_messages[i].isStreaming) {
            _messages[i] = _messages[i].copyWith(isStreaming: false);
          }
        }
        final next = _simulatedQueue[_simStep % _simulatedQueue.length];
        _messages.add(next.copyWith(isStreaming: true));
        _simStep++;
      });
      if (_autoScroll) {
        _scrollToBottom();
      }
    });
  }

  @override
  void dispose() {
    _simulationTimer?.cancel();
    _scrollController.dispose();
    super.dispose();
  }

  void _scrollToBottom() {
    WidgetsBinding.instance.addPostFrameCallback((_) {
      if (_scrollController.hasClients) {
        _scrollController.animateTo(
          _scrollController.position.maxScrollExtent,
          duration: const Duration(milliseconds: 280),
          curve: Curves.easeOut,
        );
      }
    });
  }

  Color get _primaryAccent =>
      _nightRedMode ? const Color(0xFFEF4444) : const Color(0xFF38BDF8);

  Color get _alertAccent =>
      _nightRedMode ? const Color(0xFFF87171) : const Color(0xFFF59E0B);

  void _togglePause() {
    setState(() {
      _isPaused = !_isPaused;
    });
  }

  void _openSettingsModal() {
    final callsignController = TextEditingController(text: _callsign);

    showModalBottomSheet(
      context: context,
      backgroundColor: const Color(0xFF131A26),
      isScrollControlled: true,
      shape: const RoundedRectangleBorder(
        borderRadius: BorderRadius.vertical(top: Radius.circular(20)),
        side: BorderSide(color: Color(0xFF283548), width: 1.5),
      ),
      builder: (context) {
        return StatefulBuilder(
          builder: (context, setModalState) {
            return Padding(
              padding: EdgeInsets.fromLTRB(
                24,
                20,
                24,
                24 + MediaQuery.of(context).viewInsets.bottom,
              ),
              child: Column(
                mainAxisSize: MainAxisSize.min,
                crossAxisAlignment: CrossAxisAlignment.start,
                children: [
                  Row(
                    mainAxisAlignment: MainAxisAlignment.spaceBetween,
                    children: [
                      Row(
                        children: [
                          Icon(Icons.tune_rounded, color: _primaryAccent, size: 24),
                          const SizedBox(width: 10),
                          Text(
                            'ATCAPTION COCKPIT SETTINGS',
                            style: TextStyle(
                              fontSize: 17,
                              fontWeight: FontWeight.w800,
                              letterSpacing: 1.0,
                              color: _primaryAccent,
                            ),
                          ),
                        ],
                      ),
                      IconButton(
                        onPressed: () => Navigator.pop(context),
                        icon: const Icon(Icons.close_rounded, size: 28),
                      ),
                    ],
                  ),
                  const Divider(color: Color(0xFF263142), height: 24),

                  // 1. Transcript Font Size
                  Row(
                    mainAxisAlignment: MainAxisAlignment.spaceBetween,
                    children: [
                      const Text(
                        'Transcript Text Size',
                        style: TextStyle(fontSize: 17, fontWeight: FontWeight.w600),
                      ),
                      Text(
                        '${_fontSize.toInt()} pt',
                        style: TextStyle(
                          fontSize: 17,
                          fontWeight: FontWeight.w800,
                          color: _alertAccent,
                        ),
                      ),
                    ],
                  ),
                  Slider(
                    value: _fontSize,
                    min: 18,
                    max: 34,
                    divisions: 8,
                    activeColor: _primaryAccent,
                    onChanged: (val) {
                      setModalState(() => _fontSize = val);
                      setState(() => _fontSize = val);
                    },
                  ),

                  const SizedBox(height: 8),

                  // 2. Own-Ship Callsign Alert Filter
                  Row(
                    children: [
                      const Expanded(
                        child: Text(
                          'Callsign Alert Highlight',
                          style: TextStyle(fontSize: 17, fontWeight: FontWeight.w600),
                        ),
                      ),
                      SizedBox(
                        width: 150,
                        child: TextField(
                          controller: callsignController,
                          textCapitalization: TextCapitalization.characters,
                          style: TextStyle(
                            fontSize: 17,
                            fontWeight: FontWeight.w800,
                            color: _alertAccent,
                          ),
                          decoration: InputDecoration(
                            isDense: true,
                            contentPadding: const EdgeInsets.symmetric(
                              horizontal: 12,
                              vertical: 10,
                            ),
                            filled: true,
                            fillColor: const Color(0xFF0A0E17),
                            border: OutlineInputBorder(
                              borderRadius: BorderRadius.circular(8),
                              borderSide: BorderSide(color: _alertAccent),
                            ),
                          ),
                          onChanged: (val) {
                            setState(() {
                              _callsign = val.trim().toUpperCase();
                            });
                          },
                        ),
                      ),
                    ],
                  ),

                  const SizedBox(height: 12),

                  // 3. Screen Dimmer
                  Row(
                    mainAxisAlignment: MainAxisAlignment.spaceBetween,
                    children: [
                      const Text(
                        'Display Dimmer',
                        style: TextStyle(fontSize: 17, fontWeight: FontWeight.w600),
                      ),
                      Text(
                        '${(_brightness * 100).round()}%',
                        style: const TextStyle(
                          fontSize: 16,
                          fontWeight: FontWeight.w700,
                          color: Color(0xFF94A3B8),
                        ),
                      ),
                    ],
                  ),
                  Slider(
                    value: _brightness,
                    min: 0.35,
                    max: 1.0,
                    activeColor: _primaryAccent,
                    onChanged: (val) {
                      setModalState(() => _brightness = val);
                      setState(() => _brightness = val);
                    },
                  ),

                  // 4. Toggles
                  SwitchListTile(
                    contentPadding: EdgeInsets.zero,
                    title: const Text(
                      'Night / NVG Red Accent Mode',
                      style: TextStyle(fontSize: 17, fontWeight: FontWeight.w600),
                    ),
                    value: _nightRedMode,
                    activeColor: _primaryAccent,
                    onChanged: (val) {
                      setModalState(() => _nightRedMode = val);
                      setState(() => _nightRedMode = val);
                    },
                  ),
                  SwitchListTile(
                    contentPadding: EdgeInsets.zero,
                    title: const Text(
                      'Auto-Scroll on Incoming Call',
                      style: TextStyle(fontSize: 17, fontWeight: FontWeight.w600),
                    ),
                    value: _autoScroll,
                    activeColor: _primaryAccent,
                    onChanged: (val) {
                      setModalState(() => _autoScroll = val);
                      setState(() => _autoScroll = val);
                    },
                  ),
                ],
              ),
            );
          },
        );
      },
    );
  }

  @override
  Widget build(BuildContext context) {
    return Scaffold(
      body: Opacity(
        opacity: _brightness,
        child: SafeArea(
          child: Column(
            children: [
              _buildTopHeader(),
              Expanded(child: _buildTranscriptArea()),
              _buildBottomControls(),
            ],
          ),
        ),
      ),
    );
  }

  /// 1. TOP BAR: App Name ("ATCaption by fanfly.dev"), Placeholder Logo, Status & Settings
  Widget _buildTopHeader() {
    return Container(
      height: 68,
      padding: const EdgeInsets.symmetric(horizontal: 18),
      decoration: const BoxDecoration(
        color: Color(0xFF131A26),
        border: Border(
          bottom: BorderSide(color: Color(0xFF263244), width: 1.5),
        ),
      ),
      child: Row(
        children: [
          // Placeholder Logo Emblem
          Container(
            width: 44,
            height: 44,
            decoration: BoxDecoration(
              color: const Color(0xFF0A0E17),
              borderRadius: BorderRadius.circular(10),
              border: Border.all(color: _primaryAccent, width: 2),
            ),
            child: Stack(
              alignment: Alignment.center,
              children: [
                Icon(Icons.flight_takeoff_rounded, color: _primaryAccent, size: 22),
                Positioned(
                  bottom: 4,
                  right: 4,
                  child: Container(
                    width: 8,
                    height: 8,
                    decoration: BoxDecoration(
                      color: _alertAccent,
                      shape: BoxShape.circle,
                    ),
                  ),
                ),
              ],
            ),
          ),
          const SizedBox(width: 12),

          // App Title & Attribution
          Column(
            mainAxisAlignment: MainAxisAlignment.center,
            crossAxisAlignment: CrossAxisAlignment.start,
            children: [
              Row(
                crossAxisAlignment: CrossAxisAlignment.baseline,
                textBaseline: TextBaseline.alphabetic,
                children: [
                  const Text(
                    'ATCaption',
                    style: TextStyle(
                      fontSize: 22,
                      fontWeight: FontWeight.w900,
                      letterSpacing: 0.4,
                      color: Colors.white,
                    ),
                  ),
                  const SizedBox(width: 8),
                  Text(
                    'by fanfly.dev',
                    style: TextStyle(
                      fontSize: 13,
                      fontWeight: FontWeight.w600,
                      color: Colors.white.withOpacity(0.55),
                    ),
                  ),
                ],
              ),
              const SizedBox(height: 2),
              Text(
                'TAIL: $_callsign  •  COM1 MONITOR',
                style: TextStyle(
                  fontSize: 11,
                  fontWeight: FontWeight.w700,
                  letterSpacing: 0.9,
                  color: _primaryAccent.withOpacity(0.85),
                ),
              ),
            ],
          ),

          const Spacer(),

          // Live RX / Paused Badge
          Container(
            padding: const EdgeInsets.symmetric(horizontal: 14, vertical: 8),
            decoration: BoxDecoration(
              color: _isPaused
                  ? _alertAccent.withOpacity(0.16)
                  : const Color(0xFF10B981).withOpacity(0.16),
              borderRadius: BorderRadius.circular(22),
              border: Border.all(
                color: _isPaused ? _alertAccent : const Color(0xFF10B981),
                width: 1.5,
              ),
            ),
            child: Row(
              children: [
                Icon(
                  _isPaused ? Icons.pause_circle_filled_rounded : Icons.graphic_eq_rounded,
                  size: 18,
                  color: _isPaused ? _alertAccent : const Color(0xFF10B981),
                ),
                const SizedBox(width: 6),
                Text(
                  _isPaused ? 'PAUSED' : 'RX LIVE',
                  style: TextStyle(
                    fontSize: 13,
                    fontWeight: FontWeight.w800,
                    letterSpacing: 0.9,
                    color: _isPaused ? _alertAccent : const Color(0xFF10B981),
                  ),
                ),
              ],
            ),
          ),

          const SizedBox(width: 14),

          // Settings Button (Glove-friendly touch target)
          SizedBox(
            height: 48,
            child: OutlinedButton.icon(
              onPressed: _openSettingsModal,
              style: OutlinedButton.styleFrom(
                foregroundColor: Colors.white,
                backgroundColor: const Color(0xFF1C2536),
                side: const BorderSide(color: Color(0xFF334155), width: 1.5),
                padding: const EdgeInsets.symmetric(horizontal: 16),
                shape: RoundedRectangleBorder(
                  borderRadius: BorderRadius.circular(10),
                ),
              ),
              icon: Icon(Icons.settings_rounded, size: 22, color: _primaryAccent),
              label: const Text(
                'SETTINGS',
                style: TextStyle(
                  fontSize: 14,
                  fontWeight: FontWeight.w800,
                  letterSpacing: 0.7,
                ),
              ),
            ),
          ),
        ],
      ),
    );
  }

  /// 2. CENTER: Real-Time Cockpit Transcript Feed
  Widget _buildTranscriptArea() {
    return Container(
      color: const Color(0xFF0A0E17),
      child: ListView.separated(
        controller: _scrollController,
        padding: const EdgeInsets.symmetric(horizontal: 18, vertical: 16),
        itemCount: _messages.length,
        separatorBuilder: (_, __) => const SizedBox(height: 12),
        itemBuilder: (context, index) {
          final item = _messages[index];
          final isAlert = item.isOwnShip ||
              (_callsign.isNotEmpty &&
                  item.text.toUpperCase().contains(_callsign.toUpperCase()));

          return Container(
            padding: const EdgeInsets.symmetric(horizontal: 18, vertical: 14),
            decoration: BoxDecoration(
              color: isAlert
                  ? const Color(0xFF162133)
                  : const Color(0xFF121824),
              borderRadius: BorderRadius.circular(12),
              border: Border.all(
                color: item.isStreaming && !_isPaused
                    ? _primaryAccent
                    : isAlert
                        ? _alertAccent.withOpacity(0.6)
                        : const Color(0xFF222D3D),
                width: item.isStreaming && !_isPaused ? 2.0 : 1.3,
              ),
            ),
            child: Column(
              crossAxisAlignment: CrossAxisAlignment.start,
              children: [
                Row(
                  children: [
                    Text(
                      item.utcTime,
                      style: const TextStyle(
                        fontSize: 13,
                        fontWeight: FontWeight.w700,
                        fontFamily: 'monospace',
                        color: Color(0xFF94A3B8),
                      ),
                    ),
                    if (isAlert && _callsign.isNotEmpty) ...[
                      const SizedBox(width: 10),
                      Container(
                        padding: const EdgeInsets.symmetric(horizontal: 8, vertical: 2),
                        decoration: BoxDecoration(
                          color: _alertAccent.withOpacity(0.2),
                          borderRadius: BorderRadius.circular(4),
                        ),
                        child: Text(
                          _callsign,
                          style: TextStyle(
                            fontSize: 12,
                            fontWeight: FontWeight.w900,
                            color: _alertAccent,
                          ),
                        ),
                      ),
                    ],
                    const Spacer(),
                    if (item.isStreaming && !_isPaused)
                      Text(
                        'LIVE STREAM',
                        style: TextStyle(
                          fontSize: 12,
                          fontWeight: FontWeight.w800,
                          letterSpacing: 0.9,
                          color: _primaryAccent,
                        ),
                      ),
                  ],
                ),
                const SizedBox(height: 6),
                _buildRichTranscriptText(item.text),
              ],
            ),
          );
        },
      ),
    );
  }

  Widget _buildRichTranscriptText(String text) {
    final escapedCallsign = RegExp.escape(_callsign);
    final pattern = RegExp(
      '($escapedCallsign|Runway\\s+\\d+[LRC]?|heading\\s+\\d{3}|squawk\\s+\\d{4}|altimeter\\s+\\d{2}\\.\\d{2}|\\d{3}\\.\\d{1,3}|\\d{1,2},\\d{3})',
      caseSensitive: false,
    );

    final spans = <TextSpan>[];
    int cursor = 0;

    for (final match in pattern.allMatches(text)) {
      if (match.start > cursor) {
        spans.add(TextSpan(text: text.substring(cursor, match.start)));
      }
      final token = match.group(0)!;
      final isOwnTail =
          _callsign.isNotEmpty && token.toUpperCase() == _callsign.toUpperCase();

      spans.add(
        TextSpan(
          text: token,
          style: TextStyle(
            color: isOwnTail ? _alertAccent : _primaryAccent,
            fontWeight: FontWeight.w900,
          ),
        ),
      );
      cursor = match.end;
    }

    if (cursor < text.length) {
      spans.add(TextSpan(text: text.substring(cursor)));
    }

    return RichText(
      text: TextSpan(
        style: TextStyle(
          fontSize: _fontSize,
          height: 1.32,
          fontWeight: FontWeight.w500,
          color: const Color(0xFFF8FAFC),
        ),
        children: spans,
      ),
    );
  }

  /// 3. BOTTOM BAR: Oversized Pause / Unpause Control & Latest Jump Button
  Widget _buildBottomControls() {
    return Container(
      height: 84,
      padding: const EdgeInsets.symmetric(horizontal: 18, vertical: 10),
      decoration: const BoxDecoration(
        color: Color(0xFF131A26),
        border: Border(
          top: BorderSide(color: Color(0xFF263244), width: 1.5),
        ),
      ),
      child: Row(
        children: [
          // Oversized Pause / Unpause Toggle
          Expanded(
            child: SizedBox(
              height: double.infinity,
              child: ElevatedButton.icon(
                onPressed: _togglePause,
                style: ElevatedButton.styleFrom(
                  backgroundColor:
                      _isPaused ? const Color(0xFF10B981) : _alertAccent,
                  foregroundColor: const Color(0xFF0A0E17),
                  elevation: 0,
                  shape: RoundedRectangleBorder(
                    borderRadius: BorderRadius.circular(12),
                  ),
                ),
                icon: Icon(
                  _isPaused ? Icons.play_arrow_rounded : Icons.pause_rounded,
                  size: 36,
                ),
                label: Text(
                  _isPaused ? 'UNPAUSE TRANSCRIPTION' : 'PAUSE TRANSCRIPTION',
                  style: const TextStyle(
                    fontSize: 20,
                    fontWeight: FontWeight.w900,
                    letterSpacing: 0.9,
                  ),
                ),
              ),
            ),
          ),
          const SizedBox(width: 14),
          // Jump to Latest Call Button
          SizedBox(
            height: double.infinity,
            child: OutlinedButton(
              onPressed: _scrollToBottom,
              style: OutlinedButton.styleFrom(
                foregroundColor: _primaryAccent,
                backgroundColor: const Color(0xFF1C2536),
                side: const BorderSide(color: Color(0xFF334155), width: 1.5),
                padding: const EdgeInsets.symmetric(horizontal: 20),
                shape: RoundedRectangleBorder(
                  borderRadius: BorderRadius.circular(12),
                ),
              ),
              child: const Column(
                mainAxisAlignment: MainAxisAlignment.center,
                children: [
                  Icon(Icons.vertical_align_bottom_rounded, size: 24),
                  SizedBox(height: 2),
                  Text(
                    'LATEST',
                    style: TextStyle(fontSize: 11, fontWeight: FontWeight.w800),
                  ),
                ],
              ),
            ),
          ),
        ],
      ),
    );
  }
}