/// Redesigned Settings modal sheet with Cockpit & Diagnostics tabs
/// (REQUIREMENTS §4, §9, §12.3, P3.8–P3.10, Q14).
library;

import 'dart:async';

import 'package:flutter/material.dart';

import '../ipc/client.dart';
import '../state/cockpit_controller.dart';
import '../state/squelch_scale.dart';
import '../theme/tokens.dart';
import 'qwerty_keyboard.dart';

enum SettingsTab { cockpit, diagnostics }

Future<void> showCockpitSettingsSheet(
  BuildContext context, {
  required CockpitController controller,
  SettingsTab initialTab = SettingsTab.cockpit,
}) {
  final screen = MediaQuery.sizeOf(context);
  return showModalBottomSheet<void>(
    context: context,
    backgroundColor: CockpitTokens.surface,
    isScrollControlled: true,
    constraints: BoxConstraints(
      maxWidth: 760,
      maxHeight: screen.height * 0.92,
    ),
    shape: const RoundedRectangleBorder(
      borderRadius: BorderRadius.vertical(top: Radius.circular(20)),
      side: BorderSide(color: CockpitTokens.modalBorder, width: 1.5),
    ),
    builder: (_) => _CockpitSettingsSheet(
      controller: controller,
      initialTab: initialTab,
    ),
  );
}

class _CockpitSettingsSheet extends StatefulWidget {
  const _CockpitSettingsSheet({
    required this.controller,
    required this.initialTab,
  });

  final CockpitController controller;
  final SettingsTab initialTab;

  @override
  State<_CockpitSettingsSheet> createState() => _CockpitSettingsSheetState();
}

class _CockpitSettingsSheetState extends State<_CockpitSettingsSheet> {
  late SettingsTab _activeTab = widget.initialTab;
  int? _fontDragPt;
  double? _radiusDragNm;
  double? _squelchDragDbfs;
  String? _statusMessage;
  bool _statusIsError = false;
  Timer? _feedbackTimer;

  @override
  void initState() {
    super.initState();
    unawaited(widget.controller.refreshState());
  }

  @override
  void dispose() {
    _feedbackTimer?.cancel();
    super.dispose();
  }

  void _setFeedback(CommandResult res, String successMsg) {
    if (!mounted) return;
    _feedbackTimer?.cancel();
    setState(() {
      if (res.ok) {
        _statusMessage = successMsg;
        _statusIsError = false;
      } else {
        _statusMessage = res.error ?? 'Command failed';
        _statusIsError = true;
      }
    });
    _feedbackTimer = Timer(Duration(seconds: res.ok ? 3 : 5), () {
      if (!mounted) return;
      setState(() => _statusMessage = null);
    });
  }

  @override
  Widget build(BuildContext context) {
    final screen = MediaQuery.sizeOf(context);
    final compact = screen.height < CockpitTokens.compactHeightThreshold;

    return ListenableBuilder(
      listenable: widget.controller,
      builder: (context, _) {
        return ConstrainedBox(
          constraints: BoxConstraints(
            maxHeight: screen.height * 0.92,
          ),
          child: SafeArea(
            top: false,
            child: Padding(
              padding: EdgeInsets.fromLTRB(
                compact ? 14 : 24,
                compact ? 12 : 16,
                compact ? 14 : 24,
                compact ? 12 : 20,
              ),
              child: Column(
                mainAxisSize: MainAxisSize.min,
                children: [
                  _buildHeader(compact: compact),
                  const Divider(color: CockpitTokens.divider, height: 18),
                  Flexible(
                    child: Stack(
                      children: [
                        SingleChildScrollView(
                          key: const Key('settings_scroll_view'),
                          child: _activeTab == SettingsTab.cockpit
                              ? _buildCockpitTab(compact: compact)
                              : _buildDiagnosticsTab(compact: compact),
                        ),
                        if (_statusMessage != null)
                          Positioned(
                            top: 4,
                            left: 0,
                            right: 0,
                            child: IgnorePointer(
                              child: _FeedbackBanner(
                                key: const Key('settings_feedback_banner'),
                                message: _statusMessage!,
                                isError: _statusIsError,
                              ),
                            ),
                          ),
                      ],
                    ),
                  ),
                ],
              ),
            ),
          ),
        );
      },
    );
  }

  Widget _buildHeader({required bool compact}) {
    return Row(
      children: [
        Expanded(
          child: Row(
            children: [
              _TabButton(
                key: const Key('tab_cockpit'),
                label: 'COCKPIT',
                icon: Icons.tune_rounded,
                selected: _activeTab == SettingsTab.cockpit,
                onTap: () => setState(() => _activeTab = SettingsTab.cockpit),
              ),
              const SizedBox(width: 8),
              _TabButton(
                key: const Key('tab_diagnostics'),
                label: 'DIAGNOSTICS',
                icon: Icons.monitor_heart_rounded,
                selected: _activeTab == SettingsTab.diagnostics,
                onTap: () => setState(() => _activeTab = SettingsTab.diagnostics),
              ),
            ],
          ),
        ),
        const SizedBox(width: 8),
        SizedBox(
          width: CockpitTokens.minTouchTarget,
          height: CockpitTokens.minTouchTarget,
          child: IconButton(
            key: const Key('settings_close_button'),
            onPressed: () => Navigator.of(context).pop(),
            icon: const Icon(Icons.close_rounded, size: 28),
          ),
        ),
      ],
    );
  }

  Widget _buildCockpitTab({required bool compact}) {
    final c = widget.controller;
    final s = c.settings;

    final fontPt = (_fontDragPt ?? s.fontSizePt)
        .clamp(CockpitTokens.fontSizeMin, CockpitTokens.fontSizeMax);
    final radiusNm = (_radiusDragNm ?? s.radiusNm)
        .clamp(CockpitTokens.radiusMinNm, CockpitTokens.radiusMaxNm)
        .toDouble();
    final squelchDb = (_squelchDragDbfs ?? rmsToDbfs(s.squelch))
        .clamp(squelchMinDbfs, squelchMaxDbfs)
        .toDouble();
    final squelchRms = dbfsToRms(squelchDb);

    return Column(
      crossAxisAlignment: CrossAxisAlignment.stretch,
      children: [
        _SectionCard(
          title: 'DISPLAY & CALLSIGN',
          children: [
            Row(
              mainAxisAlignment: MainAxisAlignment.spaceBetween,
              children: [
                const Text(
                  'Transcript Text Size',
                  style: TextStyle(fontSize: 16, fontWeight: FontWeight.w600),
                ),
                Text(
                  '$fontPt pt',
                  key: const Key('font_size_value'),
                  style: const TextStyle(
                    fontSize: 16,
                    fontWeight: FontWeight.w800,
                    color: CockpitTokens.alertAccent,
                  ),
                ),
              ],
            ),
            Slider(
              key: const Key('font_size_slider'),
              value: fontPt.toDouble(),
              min: CockpitTokens.fontSizeMin.toDouble(),
              max: CockpitTokens.fontSizeMax.toDouble(),
              divisions: CockpitTokens.fontSizeDivisions,
              activeColor: CockpitTokens.primaryAccent,
              onChanged: (val) {
                final pt = val.round();
                setState(() => _fontDragPt = pt);
                c.setFontSizeLive(pt);
              },
              onChangeEnd: (val) async {
                final pt = val.round();
                setState(() => _fontDragPt = null);
                final res = await c.commitFontSize(pt);
                _setFeedback(res, 'Font size saved ($pt pt)');
              },
            ),
            const SizedBox(height: 6),
            _TextFieldButtonRow(
              buttonKey: const Key('callsign_setting_row'),
              label: 'Ownship Callsign',
              value: s.callsign.isNotEmpty ? s.callsign : 'NOT SET',
              isMuted: s.callsign.isEmpty,
              onTap: () async {
                await showCockpitKeyboardDialog(
                  context,
                  title: 'OWNSHIP CALLSIGN',
                  initialValue: s.callsign,
                  maxLength: 16,
                  hintText: 'Tail / callsign e.g. N532SL',
                  allowSpace: true,
                  allowDash: true,
                  onSubmit: (val) async {
                    final res = await c.setCallsign(val);
                    if (res.ok) {
                      _setFeedback(res, 'Callsign updated ($val)');
                    }
                    return res;
                  },
                );
              },
            ),
          ],
        ),
        const SizedBox(height: 12),
        _SectionCard(
          title: 'LOCATION & HOTWORDS',
          children: [
            _buildLocationControls(c, s),
            const SizedBox(height: 12),
            const Text(
              'Airport Hotword Radius',
              style: TextStyle(fontSize: 16, fontWeight: FontWeight.w600),
            ),
            const SizedBox(height: 2),
            const Text(
              'Helps the transcription engine recognize nearby airport names. Too large a radius adds extra names that can confuse the engine and lower accuracy.',
              key: Key('radius_subtitle'),
              style: TextStyle(fontSize: 12, color: CockpitTokens.textMuted),
            ),
            Row(
              children: [
                Expanded(
                  child: Slider(
                    key: const Key('radius_slider'),
                    value: radiusNm,
                    min: CockpitTokens.radiusMinNm,
                    max: CockpitTokens.radiusMaxNm,
                    divisions: CockpitTokens.radiusDivisions,
                    activeColor: CockpitTokens.primaryAccent,
                    onChanged: (val) => setState(() => _radiusDragNm = val),
                    onChangeEnd: (val) async {
                      final nm = val.roundToDouble();
                      setState(() => _radiusDragNm = null);
                      final res = await c.setHotwordRadius(nm);
                      _setFeedback(res, 'Hotword radius updated (${nm.round()} NM)');
                    },
                  ),
                ),
                const SizedBox(width: 8),
                SizedBox(
                  width: 60,
                  child: Text(
                    '${radiusNm.round()} NM',
                    key: const Key('radius_value'),
                    textAlign: TextAlign.right,
                    style: const TextStyle(
                      fontSize: 15,
                      fontWeight: FontWeight.w800,
                      color: CockpitTokens.primaryAccent,
                    ),
                  ),
                ),
              ],
            ),
          ],
        ),
        const SizedBox(height: 12),
        _SectionCard(
          title: 'AUDIO & DIAGNOSTIC LOGGING',
          children: [
            Row(
              mainAxisAlignment: MainAxisAlignment.spaceBetween,
              children: [
                const Expanded(
                  child: Text(
                    'Gate Squelch Threshold',
                    style: TextStyle(fontSize: 16, fontWeight: FontWeight.w600),
                  ),
                ),
                Text(
                  formatSquelchLabel(squelchRms),
                  key: const Key('squelch_value'),
                  style: const TextStyle(
                    fontSize: 14,
                    fontWeight: FontWeight.w800,
                    fontFamily: CockpitTokens.monoFontFamily,
                    color: CockpitTokens.primaryAccent,
                  ),
                ),
              ],
            ),
            Slider(
              key: const Key('squelch_slider'),
              value: squelchDb,
              min: squelchMinDbfs,
              max: squelchMaxDbfs,
              divisions: squelchSliderDivisions,
              activeColor: CockpitTokens.primaryAccent,
              onChanged: (val) => setState(() => _squelchDragDbfs = val),
              onChangeEnd: (val) async {
                final rms = dbfsToRms(val);
                setState(() => _squelchDragDbfs = null);
                final res = await c.setSquelch(rms);
                _setFeedback(res, 'Squelch updated (${formatSquelchLabel(rms)})');
              },
            ),
            const SizedBox(height: 4),
            ConstrainedBox(
              constraints: const BoxConstraints(minHeight: CockpitTokens.minTouchTarget),
              child: SwitchListTile(
                key: const Key('logging_switch'),
                contentPadding: EdgeInsets.zero,
                title: const Text(
                  'Save Audio / Transcript for Diagnosis',
                  style: TextStyle(fontSize: 16, fontWeight: FontWeight.w600),
                ),
                subtitle: const Text(
                  'Writes gated WAV + JSONL logs (2 hr / 512 MB cap)',
                  style: TextStyle(fontSize: 12, color: CockpitTokens.textMuted),
                ),
                value: s.loggingEnabled,
                activeThumbColor: CockpitTokens.primaryAccent,
                onChanged: (val) async {
                  final res = await c.setLogging(val);
                  _setFeedback(
                    res,
                    val ? 'Diagnostic logging enabled' : 'Diagnostic logging disabled',
                  );
                },
              ),
            ),
          ],
        ),
      ],
    );
  }

  Widget _buildLocationControls(CockpitController c, AppSettings s) {
    final gpsAvail = s.gpsAvailable;
    final badgeColor = gpsAvail ? CockpitTokens.liveGreen : CockpitTokens.alertAccent;
    final hasCoords = s.gpsLat != null && s.gpsLon != null;
    final gpsCoords = hasCoords
        ? '${s.gpsLat!.toStringAsFixed(4)}, ${s.gpsLon!.toStringAsFixed(4)}'
        : null;

    return Column(
      crossAxisAlignment: CrossAxisAlignment.stretch,
      children: [
        Row(
          children: [
            Icon(
              gpsAvail ? Icons.gps_fixed_rounded : Icons.gps_off_rounded,
              size: 18,
              color: badgeColor,
            ),
            const SizedBox(width: 8),
            const Expanded(
              child: Text(
                'Current Location',
                style: TextStyle(fontSize: 16, fontWeight: FontWeight.w600),
              ),
            ),
            Container(
              key: const Key('gps_status_badge'),
              padding: const EdgeInsets.symmetric(horizontal: 10, vertical: 4),
              decoration: BoxDecoration(
                color: badgeColor.withValues(alpha: 0.16),
                borderRadius: BorderRadius.circular(6),
                border: Border.all(color: badgeColor.withValues(alpha: 0.7)),
              ),
              child: Text(
                gpsAvail ? 'GPS AVAILABLE' : 'GPS UNAVAILABLE',
                style: TextStyle(
                  fontSize: 11,
                  fontWeight: FontWeight.w800,
                  letterSpacing: 0.5,
                  color: badgeColor,
                ),
              ),
            ),
          ],
        ),
        const SizedBox(height: 6),
        if (gpsAvail)
          Text(
            gpsCoords != null
                ? 'Using live GPS fix ($gpsCoords) for airport hotwords.'
                : 'Using live GPS fix for airport hotwords.',
            style: const TextStyle(
              fontSize: 13,
              fontWeight: FontWeight.w500,
              color: CockpitTokens.textMuted,
            ),
          )
        else ...[
          const Text(
            'GPS not available — enter nearby airport code manually.',
            style: TextStyle(
              fontSize: 13,
              fontWeight: FontWeight.w500,
              color: CockpitTokens.textMuted,
            ),
          ),
          const SizedBox(height: 10),
          _TextFieldButtonRow(
            buttonKey: const Key('location_setting_row'),
            label: 'Manual Airport Code',
            subtitle: s.locationName ?? 'Enter ICAO or FAA code (e.g. KE16, E16, KPAO)',
            subtitleKey: const Key('location_name_subtitle'),
            value: s.locationIdent ?? 'NOT SET',
            isMuted: s.locationIdent == null,
            onTap: () async {
              await showCockpitKeyboardDialog(
                context,
                title: 'MANUAL AIRPORT CODE',
                initialValue: s.locationIdent ?? '',
                maxLength: 8,
                hintText: 'ICAO or FAA code (e.g. KE16, E16, KPAO)',
                allowSpace: false,
                allowDash: false,
                onSubmit: (val) async {
                  final res = await c.setLocationIdent(val);
                  if (res.ok) {
                    _setFeedback(res, 'Location updated ($val)');
                  }
                  return res;
                },
              );
            },
          ),
        ],
      ],
    );
  }

  Widget _buildDiagnosticsTab({required bool compact}) {
    final c = widget.controller;
    final s = c.settings;
    final conn = c.connection;
    final connLabel = switch (conn.status) {
      ConnectionStatus.connected => 'CONNECTED',
      ConnectionStatus.connecting => 'CONNECTING',
      ConnectionStatus.reconnecting => 'RECONNECTING',
      ConnectionStatus.disconnected => 'DISCONNECTED',
    };
    final connColor = conn.isConnected
        ? CockpitTokens.liveGreen
        : conn.status == ConnectionStatus.disconnected
            ? CockpitTokens.errorRed
            : CockpitTokens.alertAccent;

    return Column(
      crossAxisAlignment: CrossAxisAlignment.stretch,
      children: [
        _SectionCard(
          title: 'SYSTEM & CONNECTION',
          children: [
            _DiagKeyValue(
              label: 'Daemon Version',
              value: c.daemonVersion.isNotEmpty ? c.daemonVersion : 'unknown',
              valueKey: const Key('diag_version'),
            ),
            const SizedBox(height: 8),
            _DiagKeyValue(
              label: 'IPC Status',
              value: connLabel,
              valueColor: connColor,
            ),
            const SizedBox(height: 8),
            _DiagKeyValue(
              label: 'IPC Endpoint',
              value: c.backend.endpointLabel,
            ),
            const SizedBox(height: 8),
            _DiagKeyValue(
              label: 'RX State',
              value: c.rxDetail.isNotEmpty
                  ? '${c.rxState.toUpperCase()} (${c.rxDetail})'
                  : c.rxState.toUpperCase(),
              valueColor: c.hasRxError ? CockpitTokens.errorRed : CockpitTokens.textPrimary,
            ),
          ],
        ),
        const SizedBox(height: 12),
        _SectionCard(
          title: 'SENSORS & AUDIO',
          children: [
            _DiagKeyValue(
              label: 'Audio Capture',
              value: c.audioStatusText,
              valueColor: switch (c.audioStatus) {
                SubsystemStatus.ok => CockpitTokens.liveGreen,
                SubsystemStatus.down => CockpitTokens.errorRed,
                SubsystemStatus.unknown => CockpitTokens.alertAccent,
              },
              valueKey: const Key('diag_audio_status'),
            ),
            const SizedBox(height: 8),
            _DiagKeyValue(
              label: 'GPS Status',
              value: switch (c.gpsStatus) {
                SubsystemStatus.ok => (s.gpsLat != null && s.gpsLon != null)
                    ? 'AVAILABLE (${s.gpsLat!.toStringAsFixed(4)}, ${s.gpsLon!.toStringAsFixed(4)})'
                    : 'AVAILABLE',
                SubsystemStatus.down => 'UNAVAILABLE',
                SubsystemStatus.unknown => 'UNKNOWN — no daemon link',
              },
              valueColor: switch (c.gpsStatus) {
                SubsystemStatus.ok => CockpitTokens.liveGreen,
                SubsystemStatus.down => CockpitTokens.alertAccent,
                SubsystemStatus.unknown => CockpitTokens.textMuted,
              },
              valueKey: const Key('diag_gps_status'),
            ),
            const SizedBox(height: 8),
            _DiagKeyValue(
              label: 'ADS-B (GDL 90)',
              value: c.adsbStatusText,
              valueColor: switch (c.adsbStatus) {
                SubsystemStatus.ok => CockpitTokens.liveGreen,
                SubsystemStatus.down => CockpitTokens.alertAccent,
                SubsystemStatus.unknown => CockpitTokens.textMuted,
              },
              valueKey: const Key('diag_gdl90_status'),
            ),
            const SizedBox(height: 8),
            _DiagKeyValue(
              label: 'Location Source',
              value: (s.locationSource ?? 'none').toUpperCase(),
              valueKey: const Key('diag_location_source'),
            ),
            const SizedBox(height: 8),
            _DiagKeyValue(
              label: 'Active Location',
              value: s.locationSource == 'gps'
                  ? (s.gpsLat != null && s.gpsLon != null
                      ? 'Live GPS Fix (${s.gpsLat!.toStringAsFixed(4)}, ${s.gpsLon!.toStringAsFixed(4)})'
                      : 'Live GPS Fix')
                  : s.locationIdent != null
                      ? (s.locationName != null
                          ? '${s.locationIdent} — ${s.locationName}'
                          : s.locationIdent!)
                      : 'None',
            ),
            const SizedBox(height: 8),
            _DiagKeyValue(
              label: 'Audio Device',
              value: s.audioDevice ?? 'default',
              valueKey: const Key('diag_audio_device'),
            ),
            const Padding(
              padding: EdgeInsets.only(top: 4, bottom: 8),
              child: Text(
                'Interactive ALSA card picker activates on Pi hardware (P5/P6).',
                style: TextStyle(fontSize: 12, color: CockpitTokens.textMuted),
              ),
            ),
            _DiagKeyValue(
              label: 'Diagnostic Logging',
              value: s.loggingEnabled ? 'ON' : 'OFF',
              valueColor:
                  s.loggingEnabled ? CockpitTokens.errorRed : CockpitTokens.textMuted,
            ),
            const SizedBox(height: 8),
            _DiagKeyValue(
              label: 'Transcript Buffer',
              value: '${c.messages.length} / ${c.maxMessages}',
            ),
          ],
        ),
        const SizedBox(height: 12),
        _SectionCard(
          title: 'HOTWORDS',
          children: [_HotwordsBody(controller: c)],
        ),
        const SizedBox(height: 12),
        _SectionCard(
          title: 'RECENT DIAGNOSTICS EVENTS',
          children: [
            if (c.diagnostics.isEmpty)
              const Text(
                'No diagnostics events recorded in this session.',
                style: TextStyle(fontSize: 13, color: CockpitTokens.textMuted),
              )
            else
              Column(
                children: [
                  for (final entry in c.diagnostics.take(25))
                    Padding(
                      padding: const EdgeInsets.only(bottom: 8),
                      child: Row(
                        crossAxisAlignment: CrossAxisAlignment.start,
                        children: [
                          _DiagLevelBadge(level: entry.level),
                          const SizedBox(width: 8),
                          Text(
                            entry.utcTime,
                            style: const TextStyle(
                              fontSize: 12,
                              fontFamily: CockpitTokens.monoFontFamily,
                              color: CockpitTokens.textMuted,
                            ),
                          ),
                          const SizedBox(width: 8),
                          Expanded(
                            child: Text(
                              entry.msg,
                              style: const TextStyle(
                                fontSize: 13,
                                color: CockpitTokens.textPrimary,
                              ),
                            ),
                          ),
                        ],
                      ),
                    ),
                ],
              ),
          ],
        ),
      ],
    );
  }
}

class _TabButton extends StatelessWidget {
  const _TabButton({
    super.key,
    required this.label,
    required this.icon,
    required this.selected,
    required this.onTap,
  });

  final String label;
  final IconData icon;
  final bool selected;
  final VoidCallback onTap;

  @override
  Widget build(BuildContext context) {
    return SizedBox(
      height: CockpitTokens.minTouchTarget,
      child: OutlinedButton.icon(
        onPressed: onTap,
        style: OutlinedButton.styleFrom(
          foregroundColor:
              selected ? CockpitTokens.bg : CockpitTokens.textPrimary,
          backgroundColor:
              selected ? CockpitTokens.primaryAccent : CockpitTokens.controlBg,
          side: BorderSide(
            color: selected
                ? CockpitTokens.primaryAccent
                : CockpitTokens.controlBorder,
            width: 1.5,
          ),
          padding: const EdgeInsets.symmetric(horizontal: 14),
          shape: RoundedRectangleBorder(borderRadius: BorderRadius.circular(10)),
        ),
        icon: Icon(icon, size: 18),
        label: Text(
          label,
          style: const TextStyle(
            fontSize: 13,
            fontWeight: FontWeight.w800,
            letterSpacing: 0.6,
          ),
        ),
      ),
    );
  }
}

class _SectionCard extends StatelessWidget {
  const _SectionCard({required this.title, required this.children});

  final String title;
  final List<Widget> children;

  @override
  Widget build(BuildContext context) {
    return Material(
      color: CockpitTokens.card,
      shape: RoundedRectangleBorder(
        borderRadius: BorderRadius.circular(12),
        side: const BorderSide(color: CockpitTokens.cardBorder, width: 1.2),
      ),
      clipBehavior: Clip.antiAlias,
      child: Padding(
        padding: const EdgeInsets.all(14),
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.stretch,
          children: [
            Text(
              title,
              style: const TextStyle(
                fontSize: 11,
                fontWeight: FontWeight.w800,
                letterSpacing: 1.0,
                color: CockpitTokens.textMuted,
              ),
            ),
            const SizedBox(height: 10),
            ...children,
          ],
        ),
      ),
    );
  }
}

class _TextFieldButtonRow extends StatelessWidget {
  const _TextFieldButtonRow({
    this.buttonKey,
    required this.label,
    required this.value,
    required this.onTap,
    this.subtitle,
    this.subtitleKey,
    this.isMuted = false,
  });

  final Key? buttonKey;
  final String label;
  final String value;
  final VoidCallback onTap;
  final String? subtitle;
  final Key? subtitleKey;
  final bool isMuted;

  @override
  Widget build(BuildContext context) {
    return Row(
      children: [
        Expanded(
          child: Column(
            crossAxisAlignment: CrossAxisAlignment.start,
            children: [
              Text(
                label,
                style: const TextStyle(fontSize: 16, fontWeight: FontWeight.w600),
              ),
              if (subtitle != null) ...[
                const SizedBox(height: 2),
                Text(
                  subtitle!,
                  key: subtitleKey,
                  style: const TextStyle(
                    fontSize: 12,
                    color: CockpitTokens.textMuted,
                  ),
                ),
              ],
            ],
          ),
        ),
        const SizedBox(width: 12),
        ConstrainedBox(
          constraints: const BoxConstraints(
            minWidth: 132,
            minHeight: CockpitTokens.minTouchTarget,
          ),
          child: OutlinedButton(
            key: buttonKey,
            onPressed: onTap,
            style: OutlinedButton.styleFrom(
              backgroundColor: CockpitTokens.bg,
              foregroundColor:
                  isMuted ? CockpitTokens.textMuted : CockpitTokens.alertAccent,
              side: BorderSide(
                color: isMuted
                    ? CockpitTokens.controlBorder
                    : CockpitTokens.alertAccent.withValues(alpha: 0.75),
                width: 1.5,
              ),
              padding: const EdgeInsets.symmetric(horizontal: 14, vertical: 10),
              shape: RoundedRectangleBorder(
                borderRadius: BorderRadius.circular(8),
              ),
            ),
            child: Row(
              mainAxisSize: MainAxisSize.min,
              children: [
                Text(
                  value,
                  style: const TextStyle(
                    fontSize: 16,
                    fontWeight: FontWeight.w800,
                    fontFamily: CockpitTokens.monoFontFamily,
                  ),
                ),
                const SizedBox(width: 8),
                const Icon(Icons.edit_rounded, size: 16),
              ],
            ),
          ),
        ),
      ],
    );
  }
}

class _FeedbackBanner extends StatelessWidget {
  const _FeedbackBanner({super.key, required this.message, required this.isError});

  final String message;
  final bool isError;

  @override
  Widget build(BuildContext context) {
    final color = isError ? CockpitTokens.errorRed : CockpitTokens.liveGreen;
    return Container(
      width: double.infinity,
      padding: const EdgeInsets.symmetric(horizontal: 12, vertical: 8),
      decoration: BoxDecoration(
        color: Color.alphaBlend(color.withValues(alpha: 0.2), CockpitTokens.surface),
        borderRadius: BorderRadius.circular(8),
        border: Border.all(color: color.withValues(alpha: 0.7)),
        boxShadow: [
          BoxShadow(
            color: CockpitTokens.bg.withValues(alpha: 0.65),
            blurRadius: 10,
            offset: const Offset(0, 3),
          ),
        ],
      ),
      child: Text(
        message,
        style: TextStyle(
          fontSize: 13,
          fontWeight: FontWeight.w700,
          color: color,
        ),
      ),
    );
  }
}

class _DiagKeyValue extends StatelessWidget {
  const _DiagKeyValue({
    required this.label,
    required this.value,
    this.valueColor = CockpitTokens.textPrimary,
    this.valueKey,
  });

  final String label;
  final String value;
  final Color valueColor;
  final Key? valueKey;

  @override
  Widget build(BuildContext context) {
    return Row(
      crossAxisAlignment: CrossAxisAlignment.start,
      children: [
        SizedBox(
          width: 150,
          child: Text(
            label,
            style: const TextStyle(
              fontSize: 13,
              fontWeight: FontWeight.w600,
              color: CockpitTokens.textMuted,
            ),
          ),
        ),
        Expanded(
          child: Text(
            value,
            key: valueKey,
            style: TextStyle(
              fontSize: 13,
              fontWeight: FontWeight.w700,
              fontFamily: CockpitTokens.monoFontFamily,
              color: valueColor,
            ),
          ),
        ),
      ],
    );
  }
}

class _DiagLevelBadge extends StatelessWidget {
  const _DiagLevelBadge({required this.level});

  final String level;

  @override
  Widget build(BuildContext context) {
    final upper = level.toUpperCase();
    final color = switch (level) {
      'error' => CockpitTokens.errorRed,
      'warn' => CockpitTokens.alertAccent,
      _ => CockpitTokens.primaryAccent,
    };
    return Container(
      padding: const EdgeInsets.symmetric(horizontal: 6, vertical: 2),
      decoration: BoxDecoration(
        color: color.withValues(alpha: 0.18),
        borderRadius: BorderRadius.circular(4),
      ),
      child: Text(
        upper,
        style: TextStyle(
          fontSize: 10,
          fontWeight: FontWeight.w900,
          color: color,
        ),
      ),
    );
  }
}

/// Diagnostics body for the effective hotword stack (§8). The dynamic layers
/// (airport overlay + ownship callsign) render expanded — they are short and
/// explain *why* the ASR hears what it hears right now; the static file layers
/// (~200 phrases across two config files) collapse behind a SHOW/HIDE toggle.
class _HotwordsBody extends StatefulWidget {
  const _HotwordsBody({required this.controller});

  final CockpitController controller;

  @override
  State<_HotwordsBody> createState() => _HotwordsBodyState();
}

class _HotwordsBodyState extends State<_HotwordsBody> {
  bool _showStatic = false;

  @override
  Widget build(BuildContext context) {
    final c = widget.controller;
    final hw = c.hotwords;
    if (hw == null) {
      return const Text(
        'Hotword stack snapshot pending — awaiting daemon state.',
        style: TextStyle(fontSize: 13, color: CockpitTokens.textMuted),
      );
    }
    final s = c.settings;
    final around = s.locationIdent != null
        ? s.locationIdent!
        : (s.locationSource == 'gps' ? 'live GPS fix' : 'no location');
    return Column(
      crossAxisAlignment: CrossAxisAlignment.start,
      children: [
        Text(
          'Stack v${hw.version ?? '?'} · boost ${hw.boost?.toStringAsFixed(1) ?? '?'} · overlay ${hw.overlayId ?? '—'}',
          style: const TextStyle(fontSize: 12, color: CockpitTokens.textMuted),
        ),
        const SizedBox(height: 10),
        Text(
          'DYNAMIC — ${hw.dynamicCount} phrases in use',
          style: const TextStyle(
            fontSize: 13,
            fontWeight: FontWeight.w600,
            color: CockpitTokens.textPrimary,
          ),
        ),
        const SizedBox(height: 2),
        Text(
          'Airport overlay around $around · ${s.radiusNm.round()} NM'
          '${hw.callsign == null ? '' : ' · ownship ${hw.callsign}'}',
          style: const TextStyle(fontSize: 12, color: CockpitTokens.textMuted),
        ),
        const SizedBox(height: 6),
        Wrap(
          key: const Key('hotwords_dynamic_chips'),
          spacing: 6,
          runSpacing: 6,
          children: [
            ...hw.overlay.map((p) => _HotwordChip(phrase: p)),
            if (hw.callsign != null)
              _HotwordChip(
                phrase: hw.callsign!,
                color: CockpitTokens.primaryAccent,
                border: CockpitTokens.primaryAccent,
              ),
          ],
        ),
        const SizedBox(height: 10),
        Row(
          children: [
            Expanded(
              child: Text(
                'STATIC — ${hw.staticCount} phrases loaded',
                style: const TextStyle(
                  fontSize: 13,
                  fontWeight: FontWeight.w600,
                  color: CockpitTokens.textPrimary,
                ),
              ),
            ),
            TextButton(
              key: const Key('hotwords_static_toggle'),
              onPressed: () => setState(() => _showStatic = !_showStatic),
              style: TextButton.styleFrom(
                foregroundColor: CockpitTokens.primaryAccent,
                padding: const EdgeInsets.symmetric(horizontal: 10),
                minimumSize: const Size(0, CockpitTokens.minTouchTarget),
              ),
              child: Text(_showStatic ? 'HIDE' : 'SHOW'),
            ),
          ],
        ),
        if (_showStatic) ...[
          const SizedBox(height: 6),
          Text(
            'ATC phraseology (${hw.staticAtc.length})',
            style: const TextStyle(fontSize: 12, color: CockpitTokens.textMuted),
          ),
          const SizedBox(height: 6),
          Wrap(
            key: const Key('hotwords_static_atc_chips'),
            spacing: 6,
            runSpacing: 6,
            children: hw.staticAtc.map((p) => _HotwordChip(phrase: p)).toList(),
          ),
          const SizedBox(height: 8),
          Text(
            'Aircraft & airlines (${hw.staticAirlines.length})',
            style: const TextStyle(fontSize: 12, color: CockpitTokens.textMuted),
          ),
          const SizedBox(height: 6),
          Wrap(
            key: const Key('hotwords_static_airlines_chips'),
            spacing: 6,
            runSpacing: 6,
            children:
                hw.staticAirlines.map((p) => _HotwordChip(phrase: p)).toList(),
          ),
        ],
      ],
    );
  }
}

/// One hotword phrase chip (Diagnostics list item).
class _HotwordChip extends StatelessWidget {
  const _HotwordChip({
    required this.phrase,
    this.color = CockpitTokens.textPrimary,
    this.border = CockpitTokens.border,
  });

  final String phrase;
  final Color color;
  final Color border;

  @override
  Widget build(BuildContext context) {
    return Container(
      padding: const EdgeInsets.symmetric(horizontal: 8, vertical: 3),
      decoration: BoxDecoration(
        color: CockpitTokens.controlBg,
        borderRadius: BorderRadius.circular(8),
        border: Border.all(color: border),
      ),
      child: Text(phrase, style: TextStyle(fontSize: 12, color: color)),
    );
  }
}
