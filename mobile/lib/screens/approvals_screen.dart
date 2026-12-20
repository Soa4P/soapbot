import 'dart:async';

import 'package:flutter/material.dart';

import '../api/client.dart';
import '../theme.dart';

/// Approval inbox. Polls the same cursor feed a headless client would use, at a
/// slower pace than chat: a decision is not a conversation, and hammering the
/// panel for a queue that changes a few times a day would only drain the battery.
///
/// Only the newest event per `(category, request)` is shown. Budget requests and
/// tool-combination requests number independently, so the category is part of the
/// key — otherwise tool request #1 would replace spend request #1. A later state
/// replaces its own request's row; the server state machine makes that unique.
class ApprovalsScreen extends StatefulWidget {
  const ApprovalsScreen({super.key, required this.api});

  final ChatApi api;

  @override
  State<ApprovalsScreen> createState() => _ApprovalsScreenState();
}

/// Why the feed cannot be read at all. Polling stops; there is nothing to wait for.
class _Blocked {
  const _Blocked(this.message);

  final String message;
}

class _ApprovalsScreenState extends State<ApprovalsScreen> {
  static const _pollEvery = Duration(seconds: 5);

  final Map<String, ApprovalEvent> _latest = {};
  Timer? _timer;
  int _cursor = 0;

  /// A poll that failed. The next successful poll clears it — the feed is fine again.
  String? _feedError;

  /// A decision that failed, with the reason the server gave. A poll does not clear
  /// it: the next tick used to wipe "a second approver is required" off the screen
  /// within five seconds, leaving a row that looked untouched and no explanation.
  String? _actionError;
  bool _deciding = false;
  _Blocked? _blocked;

  /// One poll at a time. They used to overlap — every five seconds however long the
  /// previous one took — and apply in arrival order, so a slow older answer moved the
  /// cursor backwards and undid a row a decision had just changed.
  bool _polling = false;

  /// Set when something asked for a poll while one was already in flight. That answer
  /// predates the request (a decision's own event, for instance), so one more poll
  /// follows it rather than the request being dropped.
  bool _pollAgain = false;

  @override
  void initState() {
    super.initState();
    unawaited(_poll());
    _timer = Timer.periodic(_pollEvery, (_) => unawaited(_poll()));
  }

  @override
  void dispose() {
    _timer?.cancel();
    super.dispose();
  }

  void _stopPolling() {
    _timer?.cancel();
    _timer = null;
  }

  /// Back to polling after a refusal. A 404 can be a server upgrade in progress, and a
  /// 403 can be fixed by the owner while the screen is open; without this the screen
  /// had no way out but leaving it.
  void _resume() {
    if (_blocked == null) return;
    setState(() {
      _blocked = null;
      _feedError = null;
    });
    _timer ??= Timer.periodic(_pollEvery, (_) => unawaited(_poll()));
    unawaited(_poll());
  }

  Future<void> _poll({bool after = false}) async {
    if (_polling) {
      if (after) _pollAgain = true;
      return;
    }
    _polling = true;
    try {
      final feed = await widget.api.approvals(after: _cursor);
      if (!mounted) return;
      if (!feed.enabled) {
        _stopPolling();
        _pollAgain = false;
        setState(() => _blocked = const _Blocked('审批流未启用。'));
        return;
      }
      var resetCursor = false;
      setState(() {
        // The cursor went backwards: the feed was reset (the server restarted and its
        // ids start over). Rows kept from before carry ids that now sort above every
        // new one, so they go. This answer was filtered by the old, larger cursor and
        // may have skipped what the restarted server already published, so the next
        // poll starts from zero instead of from the new cursor.
        if (feed.cursor < _cursor) {
          _latest.clear();
          resetCursor = true;
        }
        for (final event in feed.events) {
          _latest[event.feedKey] = event;
        }
        _cursor = resetCursor ? 0 : feed.cursor;
        _feedError = null;
      });
      if (resetCursor) _pollAgain = true;
    } catch (error) {
      if (!mounted) return;
      if (error is ApiException && (error.status == 403 || error.status == 404)) {
        // Not a hiccup: this account cannot read the feed right now. Polling on produced
        // a refusal every five seconds — and an audit row for each.
        _stopPolling();
        _pollAgain = false;
        setState(() => _blocked = _Blocked(error.message));
        return;
      }
      setState(() => _feedError = '$error');
    } finally {
      _polling = false;
      if (_pollAgain) {
        _pollAgain = false;
        if (mounted) unawaited(_poll());
      }
    }
  }

  Future<void> _decide(ApprovalEvent event, String kind) async {
    if (_deciding) return;
    setState(() {
      _deciding = true;
      _actionError = null;
    });
    try {
      if (event.isToolCombination) {
        await widget.api.decideToolApproval(event.requestId, kind);
      } else {
        await widget.api.decideApproval(event.requestId, kind, event.sessionKey);
      }
      // The decision publishes its own event; poll once so the row changes state
      // without waiting for the next tick. `after: true` guarantees that poll runs even
      // if the periodic tick is mid-flight right now.
      await _poll(after: true);
    } catch (error) {
      if (mounted) setState(() => _actionError = '$error');
    } finally {
      if (mounted) setState(() => _deciding = false);
    }
  }

  @override
  Widget build(BuildContext context) {
    final rows = _latest.values.toList()
      ..sort((a, b) => b.id.compareTo(a.id));
    final actionError = _actionError;
    final feedError = _feedError;
    final blocked = _blocked;
    return Scaffold(
      appBar: AppBar(
        title: const Text('审批'),
        actions: [
          IconButton(
            tooltip: '刷新',
            onPressed: _deciding || blocked != null ? null : () => unawaited(_poll()),
            icon: const Icon(Icons.refresh),
          ),
        ],
      ),
      body: Column(
        children: [
          if (blocked != null)
            Container(
              width: double.infinity,
              color: dangerSoft,
              padding: const EdgeInsets.all(12),
              child: Text(
                blocked.message,
                style: const TextStyle(color: danger),
              ),
            )
          else ...[
            if (feedError != null)
              Container(
                width: double.infinity,
                color: dangerSoft,
                padding: const EdgeInsets.all(12),
                child: Text(
                  feedError,
                  style: const TextStyle(color: danger),
                ),
              ),
            if (actionError != null)
              Container(
                width: double.infinity,
                color: dangerSoft,
                padding: const EdgeInsets.all(12),
                child: Row(
                  children: [
                    Expanded(
                      child: Text(
                        actionError,
                        style: const TextStyle(color: danger),
                      ),
                    ),
                    // The reason stays until it is dealt with; this is how it is dismissed.
                    IconButton(
                      tooltip: '知道了',
                      onPressed: () => setState(() => _actionError = null),
                      icon: const Icon(Icons.close, size: 18),
                    ),
                  ],
                ),
              ),
          ],
          Expanded(
            child: blocked != null
                // The feed is off for this account: say so, not "nothing pending".
                ? ListView(
                    children: [
                      const SizedBox(height: 120),
                      const Center(
                        child: Padding(
                          padding: EdgeInsets.symmetric(horizontal: 32),
                          child: Text(
                            '这个账号看不到审批流。',
                            textAlign: TextAlign.center,
                            style: TextStyle(fontWeight: FontWeight.w600, color: ink),
                          ),
                        ),
                      ),
                      const SizedBox(height: 12),
                      Center(
                        child: OutlinedButton(onPressed: _resume, child: const Text('重试')),
                      ),
                    ],
                  )
                : RefreshIndicator(
                    onRefresh: _poll,
                    child: rows.isEmpty ? _empty(_feedError != null) : _list(rows),
                  ),
          ),
        ],
      ),
    );
  }

  Widget _empty(bool feedFailed) {
    if (feedFailed) {
      // The list has never loaded: that is not the same as "nothing is pending".
      return ListView(
        children: const [
          SizedBox(height: 120),
          Center(
            child: Text('审批流读取失败，下拉重试。',
                style: TextStyle(fontWeight: FontWeight.w600, color: ink)),
          ),
        ],
      );
    }
    return ListView(
      children: const [
        SizedBox(height: 120),
        Center(child: Text('还没有审批事件')),
        SizedBox(height: 8),
        Center(
          child: Text(
            '消费申请或跨类工具组合待批时，这里会显示。',
            style: TextStyle(color: ink3),
          ),
        ),
      ],
    );
  }

  Widget _list(List<ApprovalEvent> rows) {
    return ListView.builder(
      padding: const EdgeInsets.all(12),
      itemCount: rows.length,
      itemBuilder: (context, index) => _Card(
        event: rows[index],
        busy: _deciding,
        onDecide: _decide,
      ),
    );
  }
}

class _Card extends StatelessWidget {
  const _Card({required this.event, required this.busy, required this.onDecide});

  final ApprovalEvent event;
  final bool busy;
  final Future<void> Function(ApprovalEvent, String) onDecide;

  @override
  Widget build(BuildContext context) {
    final pending = event.isPending;
    return Card(
      margin: const EdgeInsets.only(bottom: 10),
      child: Padding(
        padding: const EdgeInsets.all(14),
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [
            Row(
              children: [
                Text('#${event.requestId}', style: const TextStyle(color: ink3)),
                const Spacer(),
                Container(
                  padding: const EdgeInsets.symmetric(horizontal: 8, vertical: 3),
                  decoration: BoxDecoration(
                    color: pending ? warnSoft : surface2,
                    borderRadius: BorderRadius.circular(6),
                  ),
                  child: Text(
                    event.statusLabel,
                    style: TextStyle(color: pending ? warn : ink2, fontSize: 12),
                  ),
                ),
              ],
            ),
            const SizedBox(height: 8),
            Text(
              event.titleLabel,
              style: const TextStyle(fontSize: 20, fontWeight: FontWeight.w600, color: ink),
            ),
            const SizedBox(height: 4),
            Text(event.purpose.isEmpty ? '(未填用途)' : event.purpose,
                style: const TextStyle(color: ink2)),
            if (event.degraded)
              const Padding(
                padding: EdgeInsets.only(top: 6),
                child: Text(
                  '已降级：允许自批，审批退化为确认框',
                  style: TextStyle(color: danger, fontSize: 12),
                ),
              ),
            if (pending) ...[
              const SizedBox(height: 10),
              Row(
                mainAxisAlignment: MainAxisAlignment.end,
                children: [
                  TextButton(
                    onPressed: busy ? null : () => unawaited(onDecide(event, 'deny')),
                    child: const Text('驳回', style: TextStyle(color: danger)),
                  ),
                  const SizedBox(width: 8),
                  FilledButton(
                    onPressed: busy ? null : () => unawaited(onDecide(event, 'approve')),
                    child: const Text('批准'),
                  ),
                ],
              ),
            ],
          ],
        ),
      ),
    );
  }
}
