import 'dart:async';
import 'dart:math' show Random;

import 'package:flutter/material.dart';

import '../api/client.dart';
import '../theme.dart';
import 'note_sheet.dart';

class ChatScreen extends StatefulWidget {
  const ChatScreen({
    super.key,
    required this.api,
    required this.session,
    required this.accountId,
  });

  final ChatApi api;
  final SessionRow session;

  /// The signed-in account's id. The conversation session
  /// `web:private:account-<id>` belongs to exactly one account, so talk mode is
  /// derived from this, never from the session list alone.
  final int accountId;

  @override
  State<ChatScreen> createState() => _ChatScreenState();
}

class _ChatScreenState extends State<ChatScreen> {
  /// The web client uses SSE; on mobile the same `after_id` cursor is polled.
  ///
  /// The server's stream is itself a 1.5 s poll, so this is the same behaviour with
  /// one fewer socket — worth saying out loud rather than implying push delivery.
  static const _interval = Duration(seconds: 2);

  final _scroll = ScrollController();
  final List<Message> _messages = [];

  /// Talk bubbles not yet matched to their archived row: answered without a receipt,
  /// or with an outcome that was lost entirely. The in-order read replaces each by
  /// `clientId` when the row carries one, by text only for an answered send against a
  /// legacy row (text alone cannot tell two sends of the same words apart).
  final List<_SettledTalk> _settled = [];

  /// How long an unconfirmed send waits for its archive row before it is shown
  /// as failed, and how many further waits a failed check may take.
  ///
  /// "Unconfirmed" exists for the send whose answer was lost after the server
  /// archived it. It must not become a state a message stays in forever: when
  /// the request never arrived, no row will ever clear it. The server archives
  /// the user row before it asks the model anything, so a tail read that
  /// succeeds after the grace and still holds no row means it was not delivered.
  static const _unconfirmedGrace = Duration(seconds: 60);
  static const _unconfirmedRechecks = 2;

  /// Grace timers of unconfirmed sends, by bubble id. A bubble that settles
  /// cancels its own.
  final Map<int, Timer> _unconfirmedTimers = {};
  Timer? _timer;
  int _cursor = 0;
  bool _loading = true;
  bool _loadingEarlier = false;
  bool _saving = false;
  bool _sending = false;
  bool _talkEnabled = false;
  bool _hasOlder = false;
  String _error = '';
  final TextEditingController _talkController = TextEditingController();

  bool get _isTalk =>
      _talkEnabled && widget.session.isWebTalk(widget.accountId.toString());

  @override
  void initState() {
    super.initState();
    _load();
    _timer = Timer.periodic(_interval, (_) => _poll());
    // One call, fire-and-forget: the flag only decides which composer is shown.
    widget.api.talkEnabled().then((enabled) {
      if (mounted) setState(() => _talkEnabled = enabled);
    }).catchError((_) {
      // degraded: an old backend without /surfaces still serves the archive;
      // the note composer stays, which is the safe default.
    });
  }

  @override
  void dispose() {
    _timer?.cancel();
    _cancelUnconfirmedTimers();
    _scroll.dispose();
    _talkController.dispose();
    super.dispose();
  }

  void _cancelUnconfirmedTimers() {
    for (final timer in _unconfirmedTimers.values) {
      timer.cancel();
    }
    _unconfirmedTimers.clear();
  }

  Future<void> _load() async {
    try {
      // `latest`, not `after_id: 0`: the first screen of an old session must show the
      // newest page. The forward cursor answers "what arrived since N", the wrong
      // question for a session with months of history.
      final page = await widget.api.messages(widget.session.sessionKey, latest: true);
      if (!mounted) return;
      setState(() {
        // The list is rebuilt from the server: no local bubble survives it.
        _settled.clear();
        _cancelUnconfirmedTimers();
        _messages
          ..clear()
          ..addAll(page.messages);
        _cursor = page.messages.isEmpty ? 0 : page.messages.last.id;
        _hasOlder = page.hasOlder;
        _error = '';
      });
      _scrollToEnd();
    } on ApiException catch (err) {
      if (mounted) setState(() => _error = err.message);
    } catch (err) {
      // A malformed row from the server throws on decoding (a cast in fromJson), not
      // an ApiException. Without this it escaped as an unhandled error and the screen
      // still showed "这个会话还没有消息" — the failure looked like an empty session.
      if (mounted) setState(() => _error = '加载失败，请稍后重试');
    } finally {
      if (mounted) setState(() => _loading = false);
    }
  }

  bool _hasRow(int id) => _messages.any((m) => m.id == id);

  /// Stable id for one talk send, echoed by the server on the archived row.
  String _newClientId() {
    final micros = DateTime.now().microsecondsSinceEpoch.toRadixString(36);
    final rand = Random.secure().nextInt(1 << 32).toRadixString(36);
    return 'm-$micros-$rand';
  }

  /// Add one archived row in server-id order; pending bubbles (negative ids) stay
  /// at the tail. The archived prefix is searched, not the whole list: starting from
  /// the end stopped at the first negative id and left an older row after the bubble.
  bool _insertArchived(Message row) {
    if (_hasRow(row.id)) return false;
    final firstPending = _messages.indexWhere((m) => m.id < 0);
    final end = firstPending < 0 ? _messages.length : firstPending;
    var at = end;
    while (at > 0 && _messages[at - 1].id > row.id) {
      at -= 1;
    }
    _messages.insert(at, row);
    return true;
  }

  /// [row] is the archive copy of a talk bubble still showing locally: drop that
  /// bubble so the archived row is its only copy. A row carrying a client id matches
  /// only that bubble; a legacy row is paired by content, oldest first, and only with
  /// a bubble whose POST answered.
  void _consumeSettled(Message row) {
    if (row.role != 'user') return;
    var at = -1;
    if (row.clientId.isNotEmpty) {
      at = _settled.indexWhere((entry) => entry.clientId == row.clientId);
    } else {
      final content = row.content.trim();
      at = _settled.indexWhere((entry) => entry.confirmed && entry.content == content);
    }
    if (at < 0) return;
    final id = _settled.removeAt(at).id;
    _messages.removeWhere((m) => m.id == id);
    _unconfirmedTimers.remove(id)?.cancel();
  }

  /// Whether the bubble [id] is still shown, waiting for its archive row.
  bool _isUnconfirmed(int id) {
    for (final message in _messages) {
      if (message.id == id) return message.state == DeliveryState.unconfirmed;
    }
    return false;
  }

  /// The same bubble, shown as a failed send. The text stays on it to copy.
  Message _failed(Message bubble) => Message(
        id: bubble.id,
        sessionKey: bubble.sessionKey,
        role: bubble.role,
        content: bubble.content,
        createdAt: bubble.createdAt,
        state: DeliveryState.sendFailed,
        reason: 'unconfirmed',
        clientId: bubble.clientId,
      );

  /// End an unconfirmed send's wait once the grace has passed: read the tail and,
  /// if the archive still holds nothing for the send, show it as an ordinary
  /// failure. The settled entry stays behind on purpose — should the row land
  /// even later, it still replaces the bubble instead of joining it.
  void _armUnconfirmedExpiry(int id, {int attempt = 0}) {
    _unconfirmedTimers.remove(id)?.cancel();
    _unconfirmedTimers[id] = Timer(_unconfirmedGrace, () async {
      _unconfirmedTimers.remove(id);
      if (!mounted || !_isUnconfirmed(id)) return;
      var checked = true;
      try {
        await _syncTail();
      } catch (_) {
        checked = false;
      }
      if (!mounted || !_isUnconfirmed(id)) return;
      if (!checked && attempt < _unconfirmedRechecks) {
        // The archive could not be read: wait another grace before settling for
        // "failed" without the check.
        _armUnconfirmedExpiry(id, attempt: attempt + 1);
        return;
      }
      setState(() {
        final index = _messages.indexWhere((m) => m.id == id);
        if (index >= 0) _messages[index] = _failed(_messages[index]);
      });
    });
  }

  /// The archived row for a talk bubble sent while the read stood at [readBefore].
  ///
  /// The server archives a turn before it answers the POST, so a read can deliver
  /// that row first. A bubble settling after its own row is already on screen must
  /// not be registered for a later swap, or both would stay.
  Message? _archiveCopy(String content, int readBefore, String clientId) {
    for (final message in _messages) {
      if (message.id > 0 && message.role == 'user' && message.clientId == clientId) {
        return message;
      }
    }
    for (final message in _messages) {
      if (message.id > readBefore &&
          message.role == 'user' &&
          message.clientId.isEmpty &&
          message.content.trim() == content) {
        return message;
      }
    }
    return null;
  }

  /// Apply rows from an in-order read (the poll, or the sync after a POST) and
  /// return how many were new. Must run inside `setState`.
  ///
  /// Only this moves [_cursor]. A single receipt never does: it can be newer than
  /// rows the read has not delivered yet, and a cursor jumped past them would hide
  /// them until the screen was reopened.
  int _applyRead(List<Message> rows) {
    var added = 0;
    for (final row in rows) {
      // Already read: a poll that started earlier can answer after a newer one.
      if (row.id <= 0 || row.id <= _cursor) continue;
      _cursor = row.id;
      _consumeSettled(row);
      if (_insertArchived(row)) added += 1;
    }
    return added;
  }

  /// Read the tail once and apply it. Rethrows whatever the transport throws: what
  /// a failed read means is the caller's to decide, because it never means the
  /// send failed.
  Future<int> _syncTail() async {
    final page = await widget.api.messages(widget.session.sessionKey, afterId: _cursor);
    var added = 0;
    if (mounted) setState(() => added = _applyRead(page.messages));
    return added;
  }

  Future<void> _poll() async {
    if (_loading || _sending) return;
    try {
      final page = await widget.api.messages(widget.session.sessionKey, afterId: _cursor);
      if (!mounted || page.messages.isEmpty) return;
      var added = 0;
      setState(() => added = _applyRead(page.messages));
      if (added > 0) _scrollToEnd();
    } catch (_) {
      // A failed poll is not worth a banner: the next tick replays the same cursor.
      // Raw transport errors are caught here too — a flaky link must not turn a
      // two-second tick into an unhandled exception.
    }
  }

  Future<void> _loadEarlier() async {
    if (_loadingEarlier || _messages.isEmpty) return;
    // The oldest archived row, not `_messages.first`: a pending bubble is negative
    // and would be sent as a cursor.
    Message? first;
    for (final message in _messages) {
      if (message.id > 0) {
        first = message;
        break;
      }
    }
    if (first == null) return;
    setState(() => _loadingEarlier = true);
    final heightBefore = _scroll.hasClients ? _scroll.position.maxScrollExtent : 0.0;
    try {
      final page = await widget.api.messages(
        widget.session.sessionKey,
        beforeId: first.id,
      );
      if (!mounted) return;
      setState(() {
        for (final row in page.messages) {
          _insertArchived(row);
        }
        _hasOlder = page.hasOlder;
      });
      if (!_scroll.hasClients) return;
      WidgetsBinding.instance.addPostFrameCallback((_) {
        if (!_scroll.hasClients) return;
        // Keep the viewport anchored on the message the user was reading, not on
        // the list head: the prepend grew the extent by exactly the new content.
        _scroll.jumpTo(_scroll.position.maxScrollExtent - heightBefore);
      });
    } on ApiException catch (err) {
      if (mounted) setState(() => _error = err.message);
    } catch (err) {
      // Same reason as _load: a malformed row is a decoding error, not an ApiException.
      if (mounted) setState(() => _error = '加载失败，请稍后重试');
    } finally {
      if (mounted) setState(() => _loadingEarlier = false);
    }
  }

  void _scrollToEnd() {
    WidgetsBinding.instance.addPostFrameCallback((_) {
      if (!_scroll.hasClients) return;
      _scroll.animateTo(
        _scroll.position.maxScrollExtent,
        duration: const Duration(milliseconds: 180),
        curve: Curves.easeOut,
      );
    });
  }

  Future<void> _addNote() async {
    final text = await showModalBottomSheet<String>(
      context: context,
      isScrollControlled: true,
      builder: (_) => const NoteSheet(),
    );
    if (text == null || !mounted) return;
    await _saveNote(text);
  }

  Future<void> _saveNote(String text) async {
    final readBefore = _cursor;
    setState(() => _saving = true);
    try {
      final note = await widget.api.note(widget.session.sessionKey, text);
      if (!mounted) return;
      // The receipt is the archived row. The poll may have delivered it already,
      // and it says nothing about what the poll has read: add it once, and never
      // move the cursor by it.
      setState(() => _insertArchived(note));
      _scrollToEnd();
    } catch (err) {
      if (!mounted) return;
      setState(() => _error = err is ApiException ? err.message : err.toString());
      await _restoreNote(text, readBefore);
    } finally {
      if (mounted) setState(() => _saving = false);
    }
  }

  /// The sheet closed when the note was submitted, so a failed save has to put the
  /// text back — otherwise the note is simply gone.
  ///
  /// The outcome may be unknown (a request can fail after the server archived it),
  /// so the tail is read first: when a copy of the note is already in the archive,
  /// resubmitting would double it, and nothing is reopened. Otherwise the sheet
  /// reopens with the text, and saving from it retries the note.
  Future<void> _restoreNote(String text, int readBefore) async {
    bool isCopy(Message row) =>
        row.id > readBefore && row.isNote && row.content.trim() == text;
    var archived = false;
    try {
      final page = await widget.api.messages(widget.session.sessionKey, afterId: readBefore);
      if (!mounted) return;
      setState(() => _applyRead(page.messages));
      archived = page.messages.any(isCopy) || _messages.any(isCopy);
    } catch (_) {
      // The archive cannot be checked: the note is offered again, not dropped.
    }
    if (!mounted) return;
    if (archived) {
      setState(() => _error = '');
      return;
    }
    final retried = await showModalBottomSheet<String>(
      context: context,
      isScrollControlled: true,
      builder: (_) => NoteSheet(initialText: text),
    );
    if (retried == null || !mounted) return;
    await _saveNote(retried);
  }

  Future<void> _sendTalk() async {
    final text = _talkController.text.trim();
    if (text.isEmpty || _sending) return;
    final readBefore = _cursor;
    final clientId = _newClientId();
    setState(() {
      _sending = true;
      _error = '';
    });
    _talkController.clear();
    // Optimistic bubble: shown immediately as `sending`. Once the POST answers it
    // shows that outcome, and it leaves the list only when its archive row does.
    final pendingId = -DateTime.now().millisecondsSinceEpoch;
    final optimistic = Message(
      id: pendingId,
      sessionKey: widget.session.sessionKey,
      role: 'user',
      content: text,
      createdAt: DateTime.now().millisecondsSinceEpoch / 1000,
      state: DeliveryState.sending,
      clientId: clientId,
    );
    setState(() => _messages.add(optimistic));
    _scrollToEnd();
    // Phase 1 — the POST. Its outcome is recorded on its own, because phase 2 (the
    // read that follows) must never be mistaken for it: a message that was accepted
    // stays accepted when the read fails.
    var result = const TalkResult(reply: '');
    var refusal = '';
    Object? failure;
    try {
      result = await widget.api.talk(text, clientId: clientId);
    } on ApiException catch (err) {
      if (err.status == 429) {
        refusal = err.message;
      } else {
        failure = err;
      }
    } catch (err) {
      failure = err;
    }
    if (!mounted) return;
    if (failure != null) {
      // 4xx is a definite refusal before the pipeline ran; a timeout, dropped link
      // or 5xx may have happened after the server archived the row. Marking the
      // latter "send failed" showed a second bubble when that row arrived. 408 is
      // a timeout reported by an intermediary: it belongs with the second group.
      final definite = failure is ApiException &&
          failure.status >= 400 &&
          failure.status < 500 &&
          failure.status != 408;
      setState(() {
        final archivedNow = _messages.any(
          (m) => m.id > 0 && m.role == 'user' && m.clientId == clientId,
        );
        final index = _messages.indexWhere((m) => m.id == pendingId);
        if (archivedNow) {
          // The poll already delivered the archive row: the bubble is its duplicate.
          _messages.removeWhere((m) => m.id == pendingId);
          _error = '';
        } else if (definite) {
          if (index >= 0) {
            _messages[index] = Message(
              id: pendingId,
              sessionKey: optimistic.sessionKey,
              role: 'user',
              content: text,
              createdAt: optimistic.createdAt,
              state: DeliveryState.sendFailed,
              reason: 'network',
              clientId: clientId,
            );
          }
          _error = failure is ApiException ? failure.message : failure.toString();
        } else {
          if (index >= 0) {
            _messages[index] = Message(
              id: pendingId,
              sessionKey: optimistic.sessionKey,
              role: 'user',
              content: text,
              createdAt: optimistic.createdAt,
              state: DeliveryState.unconfirmed,
              clientId: clientId,
            );
          }
          if (!_settled.any((entry) => entry.id == pendingId)) {
            _settled.add(_SettledTalk(
              id: pendingId,
              clientId: clientId,
              content: text,
              confirmed: false,
            ));
          }
          _error = '';
        }
        _sending = false;
      });
      if (!definite) {
        // No row may ever come: the grace turns the wait into a visible failure.
        _armUnconfirmedExpiry(pendingId);
        // Check whether the turn was archived anyway; the poll replays later if this fails.
        try {
          await _syncTail();
        } catch (_) {
          // degraded: the next poll replays from the same cursor.
        }
      }
      return;
    }
    // The POST answered, so the archive holds a row for this bubble. The receipt
    // names it; failing that, the poll may have delivered it already (a poll that
    // started before the send can answer after it). Either way the bubble gives
    // way to that row now. The row does not move the cursor — rows the poll has
    // not delivered yet may sit before it.
    setState(() {
      final receipt = result.message;
      final archived = receipt != null && receipt.id > 0
          ? receipt
          : _archiveCopy(text, readBefore, clientId);
      if (archived != null) {
        _messages.removeWhere((m) => m.id == pendingId);
        _insertArchived(archived);
      } else {
        // Nothing names the row yet: keep the bubble showing the outcome until the
        // poll delivers it. A failed read is retried by reading again — resending
        // would archive the text twice.
        if (!_settled.any((entry) => entry.id == pendingId)) {
          _settled.add(_SettledTalk(
            id: pendingId,
            clientId: clientId,
            content: text,
            confirmed: true,
          ));
        }
        final index = _messages.indexWhere((m) => m.id == pendingId);
        if (index >= 0) {
          _messages[index] = Message(
            id: pendingId,
            sessionKey: optimistic.sessionKey,
            role: 'user',
            content: text,
            createdAt: optimistic.createdAt,
            state: refusal.isEmpty ? DeliveryState.ok : DeliveryState.rejected,
            reason: refusal,
            clientId: clientId,
          );
        }
      }
      if (refusal.isNotEmpty) _error = refusal;
    });
    if (refusal.isEmpty && result.reply.isEmpty) {
      ScaffoldMessenger.of(context).showSnackBar(
        const SnackBar(content: Text('机器人没有回复'), duration: Duration(seconds: 2)),
      );
    }
    // Phase 2 — the read. A failure here is not a failure of the send: the bubble
    // keeps its outcome and the poll retries the read.
    try {
      final added = await _syncTail();
      if (mounted && added > 0) _scrollToEnd();
    } catch (_) {
      // degraded: the next poll replays from the same cursor.
    } finally {
      if (mounted) setState(() => _sending = false);
    }
  }

  @override
  Widget build(BuildContext context) {
    return Scaffold(
      appBar: AppBar(
        title: Column(
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [
            Text(widget.session.label),
            Text(widget.session.sessionKey,
                style: const TextStyle(fontFamily: 'monospace', fontSize: 10, color: ink3)),
          ],
        ),
      ),
      body: Column(
        children: [
          if (!_isTalk)
            Container(
              width: double.infinity,
              color: warnSoft,
              padding: const EdgeInsets.symmetric(horizontal: 14, vertical: 8),
              child: const Text('这里只记录，不发送。对方在 QQ 里看不到这些内容。',
                  style: TextStyle(fontSize: 11, color: warn)),
          ),
          Expanded(
            child: _loading
                ? const Center(child: CircularProgressIndicator())
                : _messages.isEmpty && _error.isEmpty
                    ? const Center(
                        child: Text('这个会话还没有消息', style: TextStyle(color: ink3)))
                    : ListView.builder(
                        controller: _scroll,
                        padding: const EdgeInsets.all(14),
                        itemCount: _messages.length + (_hasOlder ? 1 : 0),
                        itemBuilder: (context, index) {
                          if (_hasOlder && index == 0) {
                            return Center(
                              child: TextButton(
                                onPressed: _loadingEarlier ? null : _loadEarlier,
                                child: Text(_loadingEarlier ? '正在读取更早的消息…' : '加载更早的消息'),
                              ),
                            );
                          }
                          final messageIndex = _hasOlder ? index - 1 : index;
                          return _Bubble(message: _messages[messageIndex]);
                        },
                      ),
          ),
          if (_error.isNotEmpty)
            Container(
              width: double.infinity,
              color: dangerSoft,
              padding: const EdgeInsets.symmetric(horizontal: 14, vertical: 6),
              child: Text(_error, style: const TextStyle(fontSize: 11, color: danger)),
            ),
          SafeArea(
            top: false,
            child: Padding(
              padding: const EdgeInsets.all(12),
              child: _isTalk ? _talkComposer() : _noteButton(),
            ),
          ),
        ],
      ),
    );
  }

  Widget _noteButton() {
    return Row(
      children: [
        Expanded(
          child: OutlinedButton.icon(
            onPressed: _saving ? null : _addNote,
            icon: const Icon(Icons.edit_note, size: 18),
            label: Text(_saving ? '保存中…' : '写一条备注'),
          ),
        ),
      ],
    );
  }

  Widget _talkComposer() {
    return Row(
      children: [
        Expanded(
          child: TextField(
            controller: _talkController,
            enabled: !_sending,
            maxLength: 4000,
            minLines: 1,
            maxLines: 4,
            textInputAction: TextInputAction.send,
            onSubmitted: (_) => _sendTalk(),
            style: const TextStyle(fontSize: 14, color: ink),
            decoration: const InputDecoration(
              hintText: '给机器人发一条消息，它会在这里回复你',
              counterText: '',
              isDense: true,
              contentPadding: EdgeInsets.symmetric(horizontal: 12, vertical: 10),
              border: OutlineInputBorder(borderRadius: BorderRadius.all(Radius.circular(10))),
            ),
          ),
        ),
        const SizedBox(width: 8),
        IconButton.filled(
          onPressed: _sending ? null : _sendTalk,
          icon: _sending
              ? const SizedBox(
                  width: 16,
                  height: 16,
                  child: CircularProgressIndicator(strokeWidth: 2),
                )
              : const Icon(Icons.send, size: 18),
        ),
      ],
    );
  }
}

class _SettledTalk {
  const _SettledTalk({
    required this.id,
    required this.clientId,
    required this.content,
    required this.confirmed,
  });

  final int id;
  final String clientId;
  final String content;
  final bool confirmed;
}

class _Bubble extends StatelessWidget {
  const _Bubble({required this.message});

  final Message message;

  @override
  Widget build(BuildContext context) {
    final mine = message.role == 'assistant';
    final note = message.isNote;
    final colour = note ? warnSoft : (mine ? const Color(0xFFEDF2FE) : surface);
    final line = note ? const Color(0xFFEFD8A8) : (mine ? const Color(0xFFCBDBFB) : border);
    final time = message.createdAt == 0
        ? ''
        : TimeOfDay.fromDateTime(
                DateTime.fromMillisecondsSinceEpoch((message.createdAt * 1000).round()))
            .format(context);
    // Delivery state badges: server-archived outcomes plus the client-side
    // optimistic states. `ok`/null renders nothing — normal messages stay clean.
    final String? stateLabel = switch (message.state) {
      DeliveryState.sending => '发送中',
      DeliveryState.sendFailed => '发送失败',
      DeliveryState.unconfirmed => '结果待确认',
      DeliveryState.rejected => '被拒绝${message.reason.isEmpty ? '' : ' (${message.reason})'}',
      DeliveryState.ok || null => null,
    };
    final stateColour = message.state == DeliveryState.rejected ? danger : ink3;

    return Align(
      alignment: note || mine ? Alignment.centerRight : Alignment.centerLeft,
      child: Container(
        constraints: BoxConstraints(maxWidth: MediaQuery.of(context).size.width * 0.82),
        margin: const EdgeInsets.only(bottom: 8),
        padding: const EdgeInsets.fromLTRB(12, 9, 12, 10),
        decoration: BoxDecoration(
          color: colour,
          border: Border.all(color: line),
          borderRadius: BorderRadius.circular(12),
        ),
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [
            Row(
              children: [
                Text(note ? '备注' : (mine ? '机器人' : (message.userName.isEmpty ? '对方' : message.userName)),
                    style: const TextStyle(fontSize: 11, fontWeight: FontWeight.w600, color: ink2)),
                if (note) ...[
                  const SizedBox(width: 6),
                  const Text('仅记录',
                      style: TextStyle(fontSize: 10, color: warn)),
                ],
                if (stateLabel != null) ...[
                  const SizedBox(width: 6),
                  Text(stateLabel,
                      style: TextStyle(fontSize: 10, color: stateColour)),
                ],
                const Spacer(),
                Text(time, style: const TextStyle(fontSize: 10, color: ink3)),
              ],
            ),
            const SizedBox(height: 4),
            Text(message.content, style: const TextStyle(fontSize: 14, height: 1.5, color: ink)),
            if (message.imageDesc != null && message.imageDesc!.isNotEmpty) ...[
              const SizedBox(height: 6),
              Text(message.imageDesc!,
                  style: const TextStyle(fontSize: 11, color: ink3)),
            ],
          ],
        ),
      ),
    );
  }
}
