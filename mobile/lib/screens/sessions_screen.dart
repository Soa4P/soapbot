import 'dart:async';

import 'package:flutter/material.dart';

import '../api/client.dart';
import '../theme.dart';
import 'approvals_screen.dart';
import 'chat_screen.dart';

class SessionsScreen extends StatefulWidget {
  const SessionsScreen({
    super.key,
    required this.api,
    required this.accountId,
    required this.canApprove,
    required this.onSignOut,
  });

  final ChatApi api;

  /// Signed-in account id, handed to the chat screen so it can recognise the
  /// conversation session that belongs to this account.
  final int accountId;

  /// Whether the account may read the approval feed. The server answers 403 to anyone
  /// else, so the button is not offered to them.
  final bool canApprove;

  final VoidCallback onSignOut;

  @override
  State<SessionsScreen> createState() => _SessionsScreenState();
}

class _SessionsScreenState extends State<SessionsScreen> {
  /// `null` until the first load has answered; after that it is never taken away.
  List<SessionRow>? _rows;
  String? _error;
  bool _loading = false;
  bool _handedOff = false;
  Timer? _timer;

  /// Which reload is current. Two can overlap (the timer and a pull-to-refresh), and
  /// the slower one must not overwrite the newer list.
  int _request = 0;

  @override
  void initState() {
    super.initState();
    unawaited(_reload());
    // The list is derived from the archive, so a new session exists only once it has
    // messages. Poll at the same pace the chat poll implies; pull-to-refresh stays.
    _timer = Timer.periodic(const Duration(seconds: 30), (_) {
      // Behind a chat route the list is not on screen, and coming back reloads it.
      if (!mounted || !(ModalRoute.of(context)?.isCurrent ?? true)) return;
      unawaited(_reload());
    });
  }

  @override
  void dispose() {
    _stopPolling();
    super.dispose();
  }

  void _stopPolling() {
    _timer?.cancel();
    _timer = null;
  }

  /// Re-reads the list. What is on screen stays until the new list arrives, and a
  /// failed refresh is reported beside it — not instead of it.
  Future<void> _reload() async {
    if (_handedOff) return;
    final request = ++_request;
    setState(() {
      _loading = true;
      _error = null;
    });
    try {
      final rows = await widget.api.sessions();
      if (!mounted || request != _request) return;
      setState(() => _rows = rows);
    } catch (error) {
      if (!mounted || request != _request) return;
      if (sessionRejected(error)) {
        // The session was revoked while the app was open. Signing out clears the
        // stored copies; otherwise every later read would fail the same way. Stop the
        // timer too, so a parent that has not replaced this screen yet is not asked
        // again every thirty seconds.
        _handedOff = true;
        _stopPolling();
        widget.onSignOut();
        return;
      }
      setState(() => _error = '$error');
    } finally {
      if (mounted && !_handedOff && request == _request) {
        setState(() => _loading = false);
      }
    }
  }

  @override
  Widget build(BuildContext context) {
    final rows = _rows;
    final error = _error;
    return Scaffold(
      appBar: AppBar(
        title: const Text('会话'),
        actions: [
          if (widget.canApprove)
            IconButton(
              tooltip: '审批',
              onPressed: () => Navigator.of(context).push(
                MaterialPageRoute<void>(
                  builder: (_) => ApprovalsScreen(api: widget.api),
                ),
              ),
              icon: const Icon(Icons.fact_check_outlined),
            ),
          IconButton(
            tooltip: '退出登录',
            onPressed: widget.onSignOut,
            icon: const Icon(Icons.logout),
          ),
        ],
      ),
      body: RefreshIndicator(
        onRefresh: _reload,
        child: Column(
          children: [
            // Only for a refresh behind a list that is already on screen: a spinner
            // replacing the list every thirty seconds is what this used to do. A first
            // load that failed is reported by `_ErrorState` below, once.
            if (_loading && rows != null) const LinearProgressIndicator(minHeight: 2),
            if (error != null && rows != null)
              Container(
                width: double.infinity,
                color: dangerSoft,
                padding: const EdgeInsets.all(12),
                child: Column(
                  crossAxisAlignment: CrossAxisAlignment.start,
                  children: [
                    const Text(
                      // A refresh failed, but the list below is the last one that loaded.
                      '刷新失败，下面是上一次读到的列表。',
                      style: TextStyle(color: danger),
                    ),
                    const SizedBox(height: 4),
                    Text(error, style: const TextStyle(color: danger, fontSize: 12)),
                  ],
                ),
              ),
            if (error != null && rows != null)
              Padding(
                padding: const EdgeInsets.only(top: 8),
                child: OutlinedButton(onPressed: _reload, child: const Text('重试')),
              ),
            Expanded(child: _body(rows, error)),
          ],
        ),
      ),
    );
  }

  Widget _body(List<SessionRow>? rows, String? error) {
    if (rows == null) {
      if (error != null) return _ErrorState(error: error, onRetry: _reload);
      return const Center(child: CircularProgressIndicator());
    }
    if (rows.isEmpty) {
      return ListView(
        children: const [
          SizedBox(height: 120),
          Center(
            child: Padding(
              padding: EdgeInsets.symmetric(horizontal: 32),
              child: Column(
                children: [
                  Text('还没有被授权的会话',
                      style: TextStyle(fontWeight: FontWeight.w600, color: ink)),
                  SizedBox(height: 6),
                  Text('让所有者用邀请码或成员授权把会话分给你。',
                      textAlign: TextAlign.center,
                      style: TextStyle(fontSize: 12, color: ink3)),
                ],
              ),
            ),
          ),
        ],
      );
    }
    return ListView.separated(
      itemCount: rows.length,
      separatorBuilder: (_, __) => const Divider(height: 1, color: border),
      itemBuilder: (context, index) {
        final row = rows[index];
        return ListTile(
          title: Text(row.label, style: const TextStyle(fontWeight: FontWeight.w600)),
          subtitle: Text(row.sessionKey,
              style: const TextStyle(fontFamily: 'monospace', fontSize: 11, color: ink3)),
          trailing: Text('${row.messageCount}',
              style: const TextStyle(fontSize: 11, color: ink3)),
          onTap: () async {
            await Navigator.of(context).push(
              MaterialPageRoute<void>(
                builder: (_) => ChatScreen(
                  api: widget.api,
                  session: row,
                  accountId: widget.accountId,
                ),
              ),
            );
            // Back from a chat: the session may have grown or, for a first
            // conversation, may not have existed when this list loaded.
            if (mounted) await _reload();
          },
        );
      },
    );
  }
}

class _ErrorState extends StatelessWidget {
  const _ErrorState({required this.error, required this.onRetry});

  final String error;
  final Future<void> Function() onRetry;

  @override
  Widget build(BuildContext context) {
    return ListView(
      children: [
        const SizedBox(height: 120),
        Center(
          child: Padding(
            padding: const EdgeInsets.symmetric(horizontal: 32),
            child: Column(
              children: [
                const Text('读取失败', style: TextStyle(fontWeight: FontWeight.w600, color: ink)),
                const SizedBox(height: 6),
                Text(error, textAlign: TextAlign.center, style: const TextStyle(fontSize: 12, color: ink3)),
                const SizedBox(height: 12),
                OutlinedButton(onPressed: onRetry, child: const Text('重试')),
              ],
            ),
          ),
        ),
      ],
    );
  }
}
