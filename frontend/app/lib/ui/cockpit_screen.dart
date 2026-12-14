/// Main cockpit transcript screen (REQUIREMENTS §3, P3.4–P3.7, P3.10).
library;

import 'package:flutter/material.dart';

import '../ipc/client.dart';
import '../state/cockpit_controller.dart';
import '../theme/tokens.dart';
import 'atcaption_logo.dart';
import 'message_card.dart';
import 'settings_sheet.dart';

class CockpitScreen extends StatefulWidget {
  const CockpitScreen({super.key, required this.controller});

  final CockpitController controller;

  @override
  State<CockpitScreen> createState() => _CockpitScreenState();
}

class _CockpitScreenState extends State<CockpitScreen> {
  final ScrollController _scrollController = ScrollController();

  bool _pinnedToBottom = true;
  bool _hasUnseenBelow = false;
  int _lastMessageCount = 0;
  String _lastTailKey = '';

  @override
  void initState() {
    super.initState();
    widget.controller.addListener(_onControllerChanged);
    _syncScrollState(initial: true);
  }

  @override
  void didUpdateWidget(covariant CockpitScreen oldWidget) {
    super.didUpdateWidget(oldWidget);
    if (oldWidget.controller != widget.controller) {
      oldWidget.controller.removeListener(_onControllerChanged);
      widget.controller.addListener(_onControllerChanged);
    }
  }

  @override
  void dispose() {
    widget.controller.removeListener(_onControllerChanged);
    _scrollController.dispose();
    super.dispose();
  }

  void _onControllerChanged() {
    _syncScrollState();
  }

  void _syncScrollState({bool initial = false}) {
    final msgs = widget.controller.messages;
    final tailKey = msgs.isEmpty ? '' : '${msgs.last.id}:${msgs.last.text.length}';
    final changed = msgs.length != _lastMessageCount || tailKey != _lastTailKey;
    _lastMessageCount = msgs.length;
    _lastTailKey = tailKey;
    if (!changed && !initial) return;

    if (_pinnedToBottom) {
      _scrollToBottom(animate: !initial);
    } else if (msgs.isNotEmpty && !_hasUnseenBelow) {
      setState(() => _hasUnseenBelow = true);
    }
  }

  void _scrollToBottom({bool animate = true}) {
    WidgetsBinding.instance.addPostFrameCallback((_) {
      if (!mounted || !_scrollController.hasClients) return;
      final target = _scrollController.position.maxScrollExtent;
      if (animate) {
        _scrollController.animateTo(
          target,
          duration: const Duration(milliseconds: 240),
          curve: Curves.easeOut,
        );
      } else {
        _scrollController.jumpTo(target);
      }
    });
  }

  void _jumpToLatest() {
    setState(() {
      _pinnedToBottom = true;
      _hasUnseenBelow = false;
    });
    _scrollToBottom();
  }

  bool _onScrollNotification(ScrollNotification notification) {
    if (!_scrollController.hasClients) return false;
    final pos = _scrollController.position;
    final atBottom = (pos.maxScrollExtent - pos.pixels) <= 60.0;
    if (atBottom != _pinnedToBottom || (atBottom && _hasUnseenBelow)) {
      setState(() {
        _pinnedToBottom = atBottom;
        if (atBottom) _hasUnseenBelow = false;
      });
    }
    return false;
  }

  void _openSettings({SettingsTab initialTab = SettingsTab.cockpit}) {
    showCockpitSettingsSheet(
      context,
      controller: widget.controller,
      initialTab: initialTab,
    );
  }

  @override
  Widget build(BuildContext context) {
    return ListenableBuilder(
      listenable: widget.controller,
      builder: (context, _) {
        return Scaffold(
          body: SafeArea(
            child: LayoutBuilder(
              builder: (context, constraints) {
                final isCompact = constraints.maxHeight < CockpitTokens.compactHeightThreshold;
                final isNarrow = constraints.maxWidth < 680;
                return Column(
                  children: [
                    _buildTopHeader(isCompact: isCompact, isNarrow: isNarrow),
                    _buildRecoveryBanner(isCompact: isCompact),
                    Expanded(child: _buildTranscriptArea(isCompact: isCompact)),
                    _buildBottomControls(isCompact: isCompact),
                  ],
                );
              },
            ),
          ),
        );
      },
    );
  }

  Widget _buildTopHeader({required bool isCompact, required bool isNarrow}) {
    final c = widget.controller;
    final s = c.settings;
    final tailText = s.callsign.isNotEmpty ? s.callsign : 'UNSET';
    final String locText;
    if (s.gpsAvailable) {
      locText = '  •  GPS';
    } else if (s.locationIdent != null) {
      locText =
          '  •  ${s.locationIdent}${(s.locationSource ?? '').isNotEmpty ? ' (${s.locationSource!.toUpperCase()})' : ''}';
    } else {
      locText = '';
    }

    return Container(
      height: isCompact ? CockpitTokens.compactHeaderHeight : CockpitTokens.headerHeight,
      padding: EdgeInsets.symmetric(horizontal: isCompact ? 12 : 18),
      decoration: const BoxDecoration(
        color: CockpitTokens.surface,
        border: Border(
          bottom: BorderSide(color: CockpitTokens.border, width: 1.5),
        ),
      ),
      child: Row(
        children: [
          AtcaptionLogoMark(
            key: const Key('app_logo_icon'),
            size: isCompact ? 38 : 44,
          ),
          SizedBox(width: isCompact ? 8 : 12),
          Expanded(
            child: Column(
              mainAxisAlignment: MainAxisAlignment.center,
              crossAxisAlignment: CrossAxisAlignment.start,
              children: [
                Row(
                  crossAxisAlignment: CrossAxisAlignment.baseline,
                  textBaseline: TextBaseline.alphabetic,
                  children: [
                    Flexible(
                      child: Text(
                        'ATCaption',
                        overflow: TextOverflow.ellipsis,
                        style: TextStyle(
                          fontSize: isCompact ? 18 : 22,
                          fontWeight: FontWeight.w900,
                          letterSpacing: 0.4,
                          color: Colors.white,
                        ),
                      ),
                    ),
                    if (!isNarrow) ...[
                      const SizedBox(width: 8),
                      Text(
                        'by fanfly.dev',
                        style: TextStyle(
                          fontSize: 13,
                          fontWeight: FontWeight.w600,
                          color: Colors.white.withValues(alpha: 0.55),
                        ),
                      ),
                    ],
                  ],
                ),
                const SizedBox(height: 2),
                Text(
                  'TAIL: $tailText$locText',
                  maxLines: 1,
                  overflow: TextOverflow.ellipsis,
                  style: TextStyle(
                    fontSize: isCompact ? 10.5 : 11,
                    fontWeight: FontWeight.w700,
                    letterSpacing: 0.8,
                    color: CockpitTokens.primaryAccent.withValues(alpha: 0.85),
                  ),
                ),
              ],
            ),
          ),
          SizedBox(width: isCompact ? 8 : 12),
          ConstrainedBox(
            constraints: const BoxConstraints(
              minWidth: CockpitTokens.minTouchTarget,
              minHeight: CockpitTokens.minTouchTarget,
            ),
            child: OutlinedButton(
              key: const Key('settings_button'),
              onPressed: () => _openSettings(),
              style: OutlinedButton.styleFrom(
                foregroundColor: Colors.white,
                backgroundColor: CockpitTokens.controlBg,
                side: const BorderSide(color: CockpitTokens.controlBorder, width: 1.5),
                minimumSize: const Size(
                  CockpitTokens.minTouchTarget,
                  CockpitTokens.minTouchTarget,
                ),
                padding: EdgeInsets.symmetric(horizontal: isNarrow ? 12 : 16),
                shape: RoundedRectangleBorder(
                  borderRadius: BorderRadius.circular(10),
                ),
              ),
              child: Row(
                mainAxisSize: MainAxisSize.min,
                children: [
                  const Icon(
                    Icons.settings_rounded,
                    size: 22,
                    color: CockpitTokens.primaryAccent,
                  ),
                  if (!isNarrow) ...[
                    const SizedBox(width: 8),
                    const Text(
                      'SETTINGS',
                      style: TextStyle(
                        fontSize: 14,
                        fontWeight: FontWeight.w800,
                        letterSpacing: 0.7,
                      ),
                    ),
                  ],
                ],
              ),
            ),
          ),
        ],
      ),
    );
  }

  Widget _buildRecoveryBanner({required bool isCompact}) {
    final c = widget.controller;
    final conn = c.connection;
    final String? message;
    final Color accent;
    final IconData icon;

    if (!conn.isConnected) {
      accent = conn.status == ConnectionStatus.disconnected
          ? CockpitTokens.errorRed
          : CockpitTokens.alertAccent;
      icon = Icons.sync_problem_rounded;
      message = switch (conn.status) {
        ConnectionStatus.connecting => 'Connecting to ATCaption daemon…',
        ConnectionStatus.reconnecting => 'Daemon connection lost — reconnecting…',
        ConnectionStatus.disconnected => 'Daemon disconnected',
        ConnectionStatus.connected => null,
      };
    } else if (c.hasRxError) {
      accent = CockpitTokens.errorRed;
      icon = Icons.error_outline_rounded;
      message = c.rxDetail.isNotEmpty
          ? 'Daemon error: ${c.rxDetail}'
          : 'Daemon reported an STT/audio error';
    } else {
      return const SizedBox.shrink();
    }

    if (message == null) return const SizedBox.shrink();

    return Container(
      key: const Key('recovery_banner'),
      width: double.infinity,
      padding: EdgeInsets.symmetric(
        horizontal: isCompact ? 12 : 18,
        vertical: isCompact ? 4 : 6,
      ),
      decoration: BoxDecoration(
        color: accent.withValues(alpha: 0.14),
        border: Border(
          bottom: BorderSide(color: accent.withValues(alpha: 0.55), width: 1),
        ),
      ),
      child: Row(
        children: [
          Icon(icon, size: 18, color: accent),
          const SizedBox(width: 8),
          Expanded(
            child: Text(
              message,
              maxLines: 1,
              overflow: TextOverflow.ellipsis,
              style: TextStyle(
                fontSize: 13,
                fontWeight: FontWeight.w700,
                color: accent,
              ),
            ),
          ),
          const SizedBox(width: 8),
          SizedBox(
            height: 48,
            child: TextButton(
              key: const Key('banner_diagnostics_button'),
              onPressed: () => _openSettings(initialTab: SettingsTab.diagnostics),
              style: TextButton.styleFrom(
                foregroundColor: CockpitTokens.textPrimary,
                padding: const EdgeInsets.symmetric(horizontal: 12),
              ),
              child: const Text(
                'DIAGNOSTICS',
                style: TextStyle(fontSize: 12, fontWeight: FontWeight.w800),
              ),
            ),
          ),
        ],
      ),
    );
  }

  Widget _buildTranscriptArea({required bool isCompact}) {
    final c = widget.controller;
    final msgs = c.messages;

    if (msgs.isEmpty) {
      return Container(
        color: CockpitTokens.bg,
        alignment: Alignment.center,
        padding: const EdgeInsets.all(24),
        child: Column(
          mainAxisSize: MainAxisSize.min,
          children: [
            Icon(
              c.isPaused ? Icons.pause_circle_outline_rounded : Icons.hearing_rounded,
              size: 42,
              color: CockpitTokens.textMuted.withValues(alpha: 0.65),
            ),
            const SizedBox(height: 10),
            Text(
              c.isPaused
                  ? 'Transcription paused'
                  : c.isConnected
                      ? 'Listening — waiting for radio traffic…'
                      : 'Waiting for daemon connection…',
              textAlign: TextAlign.center,
              style: const TextStyle(
                fontSize: 16,
                fontWeight: FontWeight.w600,
                color: CockpitTokens.textMuted,
              ),
            ),
          ],
        ),
      );
    }

    return Container(
      color: CockpitTokens.bg,
      child: NotificationListener<ScrollNotification>(
        onNotification: _onScrollNotification,
        child: ListView.separated(
          key: const Key('transcript_feed'),
          controller: _scrollController,
          padding: EdgeInsets.symmetric(
            horizontal: isCompact ? 12 : 18,
            vertical: isCompact ? 10 : 16,
          ),
          itemCount: msgs.length,
          separatorBuilder: (_, _) => SizedBox(height: isCompact ? 8 : 12),
          itemBuilder: (context, index) {
            final item = msgs[index];
            return MessageCard(
              key: ValueKey<String>(item.id),
              item: item,
              callsign: c.settings.callsign,
              fontSizePt: c.settings.fontSizePt,
              isPaused: c.isPaused,
              compact: isCompact,
            );
          },
        ),
      ),
    );
  }

  Widget _buildBottomControls({required bool isCompact}) {
    final c = widget.controller;
    final paused = c.isPaused;

    return Container(
      height: isCompact ? CockpitTokens.compactFooterHeight : CockpitTokens.footerHeight,
      padding: EdgeInsets.symmetric(
        horizontal: isCompact ? 12 : 18,
        vertical: isCompact ? 6 : 10,
      ),
      decoration: const BoxDecoration(
        color: CockpitTokens.surface,
        border: Border(
          top: BorderSide(color: CockpitTokens.border, width: 1.5),
        ),
      ),
      child: Row(
        children: [
          Expanded(
            child: SizedBox(
              height: double.infinity,
              child: ConstrainedBox(
                constraints: const BoxConstraints(minHeight: CockpitTokens.minTouchTarget),
                child: ElevatedButton.icon(
                  key: const Key('pause_button'),
                  onPressed: c.isConnected ? () => c.togglePause() : null,
                  style: ElevatedButton.styleFrom(
                    backgroundColor:
                        paused ? CockpitTokens.liveGreen : CockpitTokens.alertAccent,
                    disabledBackgroundColor: CockpitTokens.controlBg,
                    foregroundColor: CockpitTokens.bg,
                    disabledForegroundColor: CockpitTokens.textMuted,
                    elevation: 0,
                    shape: RoundedRectangleBorder(
                      borderRadius: BorderRadius.circular(12),
                    ),
                  ),
                  icon: Icon(
                    paused ? Icons.play_arrow_rounded : Icons.pause_rounded,
                    size: isCompact ? 28 : 36,
                  ),
                  label: Text(
                    paused ? 'UNPAUSE TRANSCRIPTION' : 'PAUSE TRANSCRIPTION',
                    maxLines: 1,
                    overflow: TextOverflow.ellipsis,
                    style: TextStyle(
                      fontSize: isCompact ? 16 : 20,
                      fontWeight: FontWeight.w900,
                      letterSpacing: 0.9,
                    ),
                  ),
                ),
              ),
            ),
          ),
          SizedBox(width: isCompact ? 10 : 14),
          SizedBox(
            height: double.infinity,
            child: ConstrainedBox(
              constraints: const BoxConstraints(
                minWidth: CockpitTokens.minTouchTarget,
                minHeight: CockpitTokens.minTouchTarget,
              ),
              child: OutlinedButton(
                key: const Key('latest_button'),
                onPressed: _jumpToLatest,
                style: OutlinedButton.styleFrom(
                  foregroundColor: CockpitTokens.primaryAccent,
                  backgroundColor: _hasUnseenBelow
                      ? CockpitTokens.primaryAccent.withValues(alpha: 0.14)
                      : CockpitTokens.controlBg,
                  side: BorderSide(
                    color: _hasUnseenBelow
                        ? CockpitTokens.primaryAccent
                        : CockpitTokens.controlBorder,
                    width: 1.5,
                  ),
                  padding: EdgeInsets.symmetric(horizontal: isCompact ? 14 : 20),
                  shape: RoundedRectangleBorder(
                    borderRadius: BorderRadius.circular(12),
                  ),
                ),
                child: Column(
                  mainAxisAlignment: MainAxisAlignment.center,
                  children: [
                    Icon(
                      Icons.vertical_align_bottom_rounded,
                      size: isCompact ? 20 : 24,
                    ),
                    const SizedBox(height: 2),
                    Text(
                      _hasUnseenBelow ? 'NEW' : 'LATEST',
                      style: const TextStyle(fontSize: 11, fontWeight: FontWeight.w800),
                    ),
                  ],
                ),
              ),
            ),
          ),
        ],
      ),
    );
  }
}
