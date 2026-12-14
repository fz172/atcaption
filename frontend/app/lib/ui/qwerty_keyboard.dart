/// Lightweight in-app QWERTY keyboard dialog for touch entry under `flutter-pi`
/// (REQUIREMENTS §3.4, §4 #2/#5, Q14).
///
/// Works simultaneously with touch buttons (for DRM/KMS panels with no OS IME)
/// and physical keyboards on macOS.
library;

import 'package:flutter/material.dart';
import 'package:flutter/services.dart';

import '../state/cockpit_controller.dart';
import '../theme/tokens.dart';

Future<bool> showCockpitKeyboardDialog(
  BuildContext context, {
  required String title,
  required String initialValue,
  required int maxLength,
  required Future<CommandResult> Function(String value) onSubmit,
  String hintText = '',
  bool allowSpace = false,
  bool allowDash = false,
}) async {
  final result = await showDialog<bool>(
    context: context,
    barrierDismissible: false,
    builder: (_) => _CockpitKeyboardDialog(
      title: title,
      initialValue: initialValue,
      maxLength: maxLength,
      hintText: hintText,
      allowSpace: allowSpace,
      allowDash: allowDash,
      onSubmit: onSubmit,
    ),
  );
  return result ?? false;
}

class _CockpitKeyboardDialog extends StatefulWidget {
  const _CockpitKeyboardDialog({
    required this.title,
    required this.initialValue,
    required this.maxLength,
    required this.hintText,
    required this.allowSpace,
    required this.allowDash,
    required this.onSubmit,
  });

  final String title;
  final String initialValue;
  final int maxLength;
  final String hintText;
  final bool allowSpace;
  final bool allowDash;
  final Future<CommandResult> Function(String value) onSubmit;

  @override
  State<_CockpitKeyboardDialog> createState() => _CockpitKeyboardDialogState();
}

class _CockpitKeyboardDialogState extends State<_CockpitKeyboardDialog> {
  late final TextEditingController _textController;
  bool _submitting = false;
  String? _errorText;

  static const List<String> _rowDigits = ['1', '2', '3', '4', '5', '6', '7', '8', '9', '0'];
  static const List<String> _rowTop = ['Q', 'W', 'E', 'R', 'T', 'Y', 'U', 'I', 'O', 'P'];
  static const List<String> _rowMid = ['A', 'S', 'D', 'F', 'G', 'H', 'J', 'K', 'L'];
  static const List<String> _rowBot = ['Z', 'X', 'C', 'V', 'B', 'N', 'M'];

  @override
  void initState() {
    super.initState();
    _textController = TextEditingController(text: widget.initialValue.toUpperCase());
  }

  @override
  void dispose() {
    _textController.dispose();
    super.dispose();
  }

  void _insertChar(String ch) {
    if (_submitting) return;
    final current = _textController.text;
    if (current.length >= widget.maxLength) return;
    final sel = _textController.selection;
    final start = sel.isValid && sel.start >= 0 ? sel.start : current.length;
    final end = sel.isValid && sel.end >= 0 ? sel.end : current.length;
    final updated = (current.substring(0, start) + ch + current.substring(end)).toUpperCase();
    final clipped = updated.length > widget.maxLength
        ? updated.substring(0, widget.maxLength)
        : updated;
    _textController.value = TextEditingValue(
      text: clipped,
      selection: TextSelection.collapsed(
        offset: (start + ch.length).clamp(0, clipped.length),
      ),
    );
    if (_errorText != null) {
      setState(() => _errorText = null);
    }
  }

  void _backspace() {
    if (_submitting) return;
    final current = _textController.text;
    if (current.isEmpty) return;
    final sel = _textController.selection;
    final start = sel.isValid && sel.start >= 0 ? sel.start : current.length;
    final end = sel.isValid && sel.end >= 0 ? sel.end : current.length;
    if (start != end) {
      final updated = current.substring(0, start) + current.substring(end);
      _textController.value = TextEditingValue(
        text: updated,
        selection: TextSelection.collapsed(offset: start),
      );
    } else if (start > 0) {
      final updated = current.substring(0, start - 1) + current.substring(start);
      _textController.value = TextEditingValue(
        text: updated,
        selection: TextSelection.collapsed(offset: start - 1),
      );
    }
    if (_errorText != null) {
      setState(() => _errorText = null);
    }
  }

  void _clear() {
    if (_submitting) return;
    _textController.clear();
    if (_errorText != null) {
      setState(() => _errorText = null);
    }
  }

  Future<void> _submit() async {
    if (_submitting) return;
    final value = _textController.text.trim().toUpperCase();
    if (value.isEmpty) {
      setState(() => _errorText = 'Value cannot be empty');
      return;
    }
    setState(() {
      _submitting = true;
      _errorText = null;
    });
    final res = await widget.onSubmit(value);
    if (!mounted) return;
    if (res.ok) {
      Navigator.of(context).pop(true);
    } else {
      setState(() {
        _submitting = false;
        _errorText = res.error ?? 'Update rejected by daemon';
      });
    }
  }

  @override
  Widget build(BuildContext context) {
    final screen = MediaQuery.sizeOf(context);
    final compact = screen.height < CockpitTokens.compactHeightThreshold;
    final keyHeight = compact ? 36.0 : 46.0;
    final rowGap = compact ? 4.0 : 6.0;
    final keyFontSize = compact ? 15.0 : 17.0;

    return Dialog(
      backgroundColor: CockpitTokens.surface,
      insetPadding: EdgeInsets.symmetric(
        horizontal: compact ? 10 : 24,
        vertical: compact ? 8 : 16,
      ),
      shape: RoundedRectangleBorder(
        borderRadius: BorderRadius.circular(16),
        side: const BorderSide(color: CockpitTokens.modalBorder, width: 1.5),
      ),
      child: ConstrainedBox(
        constraints: BoxConstraints(
          maxWidth: 720,
          maxHeight: screen.height - (compact ? 16 : 32),
        ),
        child: SingleChildScrollView(
          padding: EdgeInsets.all(compact ? 12 : 16),
          child: Column(
            mainAxisSize: MainAxisSize.min,
            crossAxisAlignment: CrossAxisAlignment.stretch,
            children: [
              Row(
                children: [
                  Expanded(
                    child: Text(
                      widget.title,
                      maxLines: 1,
                      overflow: TextOverflow.ellipsis,
                      style: TextStyle(
                        fontSize: compact ? 15 : 17,
                        fontWeight: FontWeight.w800,
                        letterSpacing: 0.8,
                        color: CockpitTokens.primaryAccent,
                      ),
                    ),
                  ),
                  SizedBox(
                    width: 48,
                    height: 48,
                    child: IconButton(
                      key: const Key('qwerty_close'),
                      onPressed: _submitting ? null : () => Navigator.of(context).pop(false),
                      icon: const Icon(Icons.close_rounded),
                    ),
                  ),
                ],
              ),
              SizedBox(height: compact ? 4 : 8),
              TextField(
                key: const Key('qwerty_input'),
                controller: _textController,
                autofocus: true,
                enabled: !_submitting,
                textCapitalization: TextCapitalization.characters,
                inputFormatters: [
                  LengthLimitingTextInputFormatter(widget.maxLength),
                  _UppercaseFormatter(
                    allowSpace: widget.allowSpace,
                    allowDash: widget.allowDash,
                  ),
                ],
                onChanged: (_) {
                  if (_errorText != null) {
                    setState(() => _errorText = null);
                  }
                },
                onSubmitted: (_) => _submit(),
                style: TextStyle(
                  fontSize: compact ? 18 : 22,
                  fontWeight: FontWeight.w800,
                  fontFamily: CockpitTokens.monoFontFamily,
                  letterSpacing: 1.4,
                  color: CockpitTokens.alertAccent,
                ),
                decoration: InputDecoration(
                  isDense: true,
                  hintText: widget.hintText,
                  hintStyle: const TextStyle(
                    fontSize: 14,
                    fontFamily: CockpitTokens.fontFamily,
                    letterSpacing: 0,
                    color: CockpitTokens.textMuted,
                  ),
                  contentPadding: EdgeInsets.symmetric(
                    horizontal: 14,
                    vertical: compact ? 10 : 12,
                  ),
                  filled: true,
                  fillColor: CockpitTokens.bg,
                  enabledBorder: OutlineInputBorder(
                    borderRadius: BorderRadius.circular(10),
                    borderSide: BorderSide(
                      color: _errorText != null
                          ? CockpitTokens.errorRed
                          : CockpitTokens.controlBorder,
                      width: 1.5,
                    ),
                  ),
                  focusedBorder: OutlineInputBorder(
                    borderRadius: BorderRadius.circular(10),
                    borderSide: BorderSide(
                      color: _errorText != null
                          ? CockpitTokens.errorRed
                          : CockpitTokens.primaryAccent,
                      width: 1.8,
                    ),
                  ),
                ),
              ),
              if (_errorText != null) ...[
                const SizedBox(height: 6),
                Text(
                  _errorText!,
                  key: const Key('qwerty_error'),
                  style: const TextStyle(
                    fontSize: 13,
                    fontWeight: FontWeight.w700,
                    color: CockpitTokens.errorRed,
                  ),
                ),
              ],
              SizedBox(height: compact ? 8 : 12),
              _buildKeyRow(_rowDigits, height: keyHeight, fontSize: keyFontSize),
              SizedBox(height: rowGap),
              _buildKeyRow(_rowTop, height: keyHeight, fontSize: keyFontSize),
              SizedBox(height: rowGap),
              _buildKeyRow(_rowMid, height: keyHeight, fontSize: keyFontSize, sidePad: 12),
              SizedBox(height: rowGap),
              Row(
                children: [
                  for (final k in _rowBot)
                    Expanded(
                      child: Padding(
                        padding: const EdgeInsets.symmetric(horizontal: 2),
                        child: _QwertyKey(
                          label: k,
                          height: keyHeight,
                          fontSize: keyFontSize,
                          onTap: () => _insertChar(k),
                        ),
                      ),
                    ),
                  if (widget.allowDash)
                    Expanded(
                      child: Padding(
                        padding: const EdgeInsets.symmetric(horizontal: 2),
                        child: _QwertyKey(
                          label: '-',
                          height: keyHeight,
                          fontSize: keyFontSize,
                          onTap: () => _insertChar('-'),
                        ),
                      ),
                    ),
                  Expanded(
                    flex: 2,
                    child: Padding(
                      padding: const EdgeInsets.symmetric(horizontal: 2),
                      child: _QwertyKey(
                        key: const Key('qwerty_backspace'),
                        label: '⌫',
                        height: keyHeight,
                        fontSize: keyFontSize,
                        background: CockpitTokens.border,
                        onTap: _backspace,
                      ),
                    ),
                  ),
                ],
              ),
              SizedBox(height: compact ? 6 : 10),
              Row(
                children: [
                  if (widget.allowSpace) ...[
                    Expanded(
                      flex: 2,
                      child: SizedBox(
                        height: CockpitTokens.minTouchTarget,
                        child: OutlinedButton(
                          key: const Key('qwerty_space'),
                          onPressed: _submitting ? null : () => _insertChar(' '),
                          style: OutlinedButton.styleFrom(
                            foregroundColor: CockpitTokens.textPrimary,
                            backgroundColor: CockpitTokens.controlBg,
                            side: const BorderSide(color: CockpitTokens.controlBorder),
                            shape: RoundedRectangleBorder(
                              borderRadius: BorderRadius.circular(8),
                            ),
                          ),
                          child: const Text(
                            'SPACE',
                            style: TextStyle(fontSize: 13, fontWeight: FontWeight.w800),
                          ),
                        ),
                      ),
                    ),
                    const SizedBox(width: 8),
                  ],
                  Expanded(
                    child: SizedBox(
                      height: CockpitTokens.minTouchTarget,
                      child: OutlinedButton(
                        key: const Key('qwerty_clear'),
                        onPressed: _submitting ? null : _clear,
                        style: OutlinedButton.styleFrom(
                          foregroundColor: CockpitTokens.textMuted,
                          backgroundColor: CockpitTokens.controlBg,
                          side: const BorderSide(color: CockpitTokens.controlBorder),
                          shape: RoundedRectangleBorder(
                            borderRadius: BorderRadius.circular(8),
                          ),
                        ),
                        child: const Text(
                          'CLEAR',
                          style: TextStyle(fontSize: 13, fontWeight: FontWeight.w800),
                        ),
                      ),
                    ),
                  ),
                  const SizedBox(width: 8),
                  Expanded(
                    child: SizedBox(
                      height: CockpitTokens.minTouchTarget,
                      child: OutlinedButton(
                        key: const Key('qwerty_cancel'),
                        onPressed: _submitting ? null : () => Navigator.of(context).pop(false),
                        style: OutlinedButton.styleFrom(
                          foregroundColor: CockpitTokens.textPrimary,
                          backgroundColor: CockpitTokens.controlBg,
                          side: const BorderSide(color: CockpitTokens.controlBorder),
                          shape: RoundedRectangleBorder(
                            borderRadius: BorderRadius.circular(8),
                          ),
                        ),
                        child: const Text(
                          'CANCEL',
                          style: TextStyle(fontSize: 13, fontWeight: FontWeight.w800),
                        ),
                      ),
                    ),
                  ),
                  const SizedBox(width: 8),
                  Expanded(
                    flex: 2,
                    child: SizedBox(
                      height: CockpitTokens.minTouchTarget,
                      child: ElevatedButton(
                        key: const Key('qwerty_apply'),
                        onPressed: _submitting ? null : _submit,
                        style: ElevatedButton.styleFrom(
                          backgroundColor: CockpitTokens.primaryAccent,
                          foregroundColor: CockpitTokens.bg,
                          shape: RoundedRectangleBorder(
                            borderRadius: BorderRadius.circular(8),
                          ),
                        ),
                        child: _submitting
                            ? const SizedBox(
                                width: 20,
                                height: 20,
                                child: CircularProgressIndicator(
                                  strokeWidth: 2.5,
                                  color: CockpitTokens.bg,
                                ),
                              )
                            : const Text(
                                'APPLY',
                                style: TextStyle(fontSize: 14, fontWeight: FontWeight.w900),
                              ),
                      ),
                    ),
                  ),
                ],
              ),
            ],
          ),
        ),
      ),
    );
  }

  Widget _buildKeyRow(
    List<String> keys, {
    required double height,
    required double fontSize,
    double sidePad = 0,
  }) {
    return Padding(
      padding: EdgeInsets.symmetric(horizontal: sidePad),
      child: Row(
        children: [
          for (final k in keys)
            Expanded(
              child: Padding(
                padding: const EdgeInsets.symmetric(horizontal: 2),
                child: _QwertyKey(
                  label: k,
                  height: height,
                  fontSize: fontSize,
                  onTap: () => _insertChar(k),
                ),
              ),
            ),
        ],
      ),
    );
  }
}

class _QwertyKey extends StatelessWidget {
  const _QwertyKey({
    super.key,
    required this.label,
    required this.height,
    required this.fontSize,
    required this.onTap,
    this.background = CockpitTokens.controlBg,
  });

  final String label;
  final double height;
  final double fontSize;
  final VoidCallback onTap;
  final Color background;

  @override
  Widget build(BuildContext context) {
    return SizedBox(
      height: height,
      child: Material(
        color: background,
        borderRadius: BorderRadius.circular(7),
        child: InkWell(
          onTap: onTap,
          borderRadius: BorderRadius.circular(7),
          child: Container(
            alignment: Alignment.center,
            decoration: BoxDecoration(
              borderRadius: BorderRadius.circular(7),
              border: Border.all(color: CockpitTokens.controlBorder, width: 1),
            ),
            child: Text(
              label,
              style: TextStyle(
                fontSize: fontSize,
                fontWeight: FontWeight.w800,
                color: CockpitTokens.textPrimary,
              ),
            ),
          ),
        ),
      ),
    );
  }
}

class _UppercaseFormatter extends TextInputFormatter {
  _UppercaseFormatter({required this.allowSpace, required this.allowDash});

  final bool allowSpace;
  final bool allowDash;

  @override
  TextEditingValue formatEditUpdate(
    TextEditingValue oldValue,
    TextEditingValue newValue,
  ) {
    final buf = StringBuffer();
    for (final rune in newValue.text.toUpperCase().runes) {
      final ch = String.fromCharCode(rune);
      final isAlnum = (rune >= 65 && rune <= 90) || (rune >= 48 && rune <= 57);
      if (isAlnum || (allowSpace && ch == ' ') || (allowDash && ch == '-')) {
        buf.write(ch);
      }
    }
    final filtered = buf.toString();
    return TextEditingValue(
      text: filtered,
      selection: TextSelection.collapsed(
        offset: newValue.selection.baseOffset.clamp(0, filtered.length),
      ),
    );
  }
}
