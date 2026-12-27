import 'dart:async';
import 'dart:convert';

import 'package:http/http.dart' as http;

/// Result of a sign-in: the cookie is stored by the caller, the account is returned.
class Account {
  const Account({required this.id, required this.username, required this.role});

  final int id;
  final String username;
  final String role;

  factory Account.fromJson(Map<String, dynamic> json) => Account(
        id: (json['id'] as num).toInt(),
        username: json['username'] as String? ?? '',
        role: json['role'] as String? ?? 'member',
      );
}

class SessionRow {
  const SessionRow({
    required this.sessionKey,
    required this.messageCount,
    required this.lastAt,
  });

  final String sessionKey;
  final int messageCount;
  final double lastAt;

  factory SessionRow.fromJson(Map<String, dynamic> json) => SessionRow(
        sessionKey: json['session_key'] as String,
        messageCount: (json['message_count'] as num?)?.toInt() ?? 0,
        lastAt: (json['last_at'] as num?)?.toDouble() ?? 0,
      );

  /// `qq:group:123` reads as `群 123`; the account's own talk session reads as
  /// 「与机器人的对话」 — the web/app/desktop ends all render that same session,
  /// and a bare `私聊 account-3` would hide that this is the conversation.
  String get label {
    if (sessionKey.startsWith('web:private:account-')) return '与机器人的对话';
    final parts = sessionKey.split(':');
    if (parts.length < 3) return sessionKey;
    final kind = parts[1];
    final id = parts.sublist(2).join(':');
    if (kind == 'group') return '群 $id';
    if (kind == 'private' || kind == 'c2c') return '私聊 $id';
    return sessionKey;
  }

  bool isWebTalk(String accountId) => sessionKey == 'web:private:account-$accountId';
}

/// Delivery state of one archived message (schema v6). `sending` / `unconfirmed`
/// never come from the server: they are the optimistic states a client shows before
/// a request settles (or while its outcome is unknown after a lost answer).
enum DeliveryState { ok, sendFailed, rejected, sending, unconfirmed }

DeliveryState? parseDeliveryState(String? raw) {
  switch (raw) {
    case 'send_failed':
      return DeliveryState.sendFailed;
    case 'rejected':
      return DeliveryState.rejected;
    case 'ok':
      return DeliveryState.ok;
    default:
      return null; // legacy rows (NULL) and unknown tokens read as ok/absent
  }
}

class Message {
  const Message({
    required this.id,
    required this.sessionKey,
    required this.role,
    required this.content,
    required this.createdAt,
    this.userName = '',
    this.imageDesc,
    this.state,
    this.reason = '',
    this.clientId = '',
  });

  final int id;
  final String sessionKey;
  final String role;
  final String content;
  final double createdAt;
  final String userName;
  final String? imageDesc;
  final DeliveryState? state;
  /// Short stable token for `rejected` rows — never prose, never the message body.
  final String reason;
  /// Client-generated send id (web talk, schema v8), echoed on the archived row.
  final String clientId;

  bool get isNote => role == 'note';

  factory Message.fromJson(Map<String, dynamic> json) => Message(
        id: (json['id'] as num).toInt(),
        sessionKey: json['session_key'] as String,
        role: json['role'] as String? ?? 'user',
        content: json['content'] as String? ?? '',
        createdAt: (json['created_at'] as num?)?.toDouble() ?? 0,
        userName: json['user_name'] as String? ?? '',
        imageDesc: json['image_desc'] as String?,
        state: parseDeliveryState(json['state'] as String?),
        reason: json['reason'] as String? ?? '',
        clientId: json['client_id'] as String? ?? '',
      );
}

class ApiException implements Exception {
  ApiException(this.status, this.message);

  final int status;
  final String message;

  bool get unauthorized => status == 401;

  @override
  String toString() => message;
}

/// 服务端是否明确表示这个会话（凭据）不能再用了。
///
/// 只有 401 算数。403 是「已认证但这个账号没有权限」（例如成员读所有者的审批流），
/// 不是会话失效；把它当成失效去清掉安全存储，等于一次权限拒绝就把用户登出。超时、
/// 连接被拒、代理返回的错误页同样不算。
bool sessionRejected(Object error) => error is ApiException && error.status == 401;

/// A history page plus whether even older messages exist.
///
/// `has_older` comes from a server-side existence probe, not from `length == limit`,
/// so a page ending exactly at the first message never leaves a dead "load earlier"
/// button on screen.
class MessagesPage {
  const MessagesPage({required this.messages, required this.hasOlder});

  final List<Message> messages;
  final bool hasOlder;
}

/// What the talk endpoint answered.
///
/// [message] is the receipt: the row the pipeline archived for this turn, shaped
/// like a row of a forward read. A client swaps its optimistic bubble for it by
/// server id instead of guessing which rows a later sync brought for it. `null`
/// when the turn was not archived, or when an older backend sent no receipt.
class TalkResult {
  const TalkResult({required this.reply, this.message});

  final String reply;
  final Message? message;
}

/// Thin client for the same endpoints the web page uses.
///
/// The session is a cookie. `http` keeps cookies only if the caller passes a
/// [http.Client] that stores them, so the app supplies one and persists the cookie
/// value in secure storage rather than in shared preferences.
class ChatApi {
  ChatApi({required this.baseUrl, http.Client? client}) : _client = client ?? http.Client();

  final String baseUrl;
  final http.Client _client;
  String? _cookie;
  String? _csrf;
  String? _token;
  static const _mutating = {'POST', 'PUT', 'PATCH', 'DELETE'};

  void restoreCookie(String? value) => _cookie = value;
  String? get cookie => _cookie;

  /// 登录返回的 Bearer token：服务端对 Bearer 请求豁免 CSRF（原生客户端没有
  /// 跨站页面可 attach header，无暴露面），所以 app 优先走 Bearer 而不是靠
  /// Cookie 过 double-submit——后者要求每次登录都重放 CSRF 值，升级安装
  /// （旧会话仍有效但 csrf 未存）会永远 403。
  void restoreToken(String? value) => _token = value;
  String? get token => _token;

  /// CSRF cookie 值：服务端 double-submit 要求变更请求回显它。HttpOnly 的会话
  /// Cookie 走 [cookie]，这个是刻意可读的那一枚。Bearer 存在时不需要它。
  void restoreCsrf(String? value) => _csrf = value;
  String? get csrf => _csrf;

  Map<String, String> _headersFor(String method) => {
        'Content-Type': 'application/json',
        'Accept': 'application/json',
        if (_token != null) 'Authorization': 'Bearer ${_token!}',
        if (_token == null && _cookie != null) 'Cookie': _cookieHeader,
        if (_token == null &&
            _csrf != null &&
            _mutating.contains(method.toUpperCase()))
          'X-CSRF-Token': _csrf!,
      };

  /// Cookie 模式下要回传的整段 `Cookie` 头。
  ///
  /// 服务端的 double-submit 比的是「请求带来的 csrf Cookie」和「X-CSRF-Token 头」。
  /// 只带会话 Cookie 时前者恒为空，变更请求一律 403——在 app 里注册的账号拿不到
  /// Bearer（见 [register]），曾经就卡在这条路径上。
  String get _cookieHeader {
    final session = _cookie!;
    final csrf = _csrf;
    if (csrf == null || csrf.isEmpty) return session;
    return '$session; soapbot_csrf=$csrf';
  }

  /// How long an ordinary request may take. A request that neither answers nor fails
  /// must not hold the caller — the launch screen waits on one, and so does
  /// pull-to-refresh.
  static const _timeout = Duration(seconds: 15);

  /// Talk runs a model turn, which can include tool calls and take much longer than
  /// the panel's other requests; the shared default would report a slow answer as a
  /// network failure.
  static const _talkTimeout = Duration(seconds: 180);

  Future<Map<String, dynamic>> _send(
    String method,
    String path, {
    Map<String, dynamic>? body,
    Duration? timeout,
  }) async {
    final uri = Uri.parse('$baseUrl$path');
    final request = http.Request(method, uri)..headers.addAll(_headersFor(method));
    if (body != null) request.body = jsonEncode(body);
    final http.Response response;
    try {
      // One deadline for the whole exchange (send + body), not one per stage.
      response = await _exchange(request).timeout(timeout ?? _timeout);
    } on TimeoutException {
      throw ApiException(0, '请求超时，请检查网络后重试');
    } on ApiException {
      // Already the type every screen handles — never rewrite it as "no connection".
      rethrow;
    } catch (err) {
      // A link that drops before an answer (http.ClientException, SocketException)
      // is a transport failure too. Every screen handles ApiException; a raw error
      // escaped the `on ApiException` handlers as an unhandled Future error, and a
      // chat that could not load looked like an empty session with no reason shown.
      throw ApiException(0, '无法连接服务器，请检查网络后重试');
    }
    _rememberCookie(response);
    // The status decides before anything is decoded. A proxy or a captive portal
    // answers with an HTML page; parsing that first turned a plain 502 into a
    // FormatException, which no `on ApiException` handler catches — and which the
    // launch path then treated as a dead session.
    if (response.statusCode >= 400) {
      throw ApiException(response.statusCode, _detailOf(response));
    }
    return _jsonObject(response.body);
  }

  Future<http.Response> _exchange(http.Request request) async {
    final streamed = await _client.send(request);
    return http.Response.fromStream(streamed);
  }

  /// `detail` when the server sent its usual error shape; the status alone otherwise.
  static String _detailOf(http.Response response) {
    final detail = _jsonObject(response.body)['detail'];
    return detail is String && detail.isNotEmpty ? detail : 'HTTP ${response.statusCode}';
  }

  static Map<String, dynamic> _jsonObject(String body) {
    if (body.isEmpty) return <String, dynamic>{};
    try {
      final decoded = jsonDecode(body);
      return decoded is Map<String, dynamic> ? decoded : <String, dynamic>{};
    } on FormatException {
      return <String, dynamic>{};
    }
  }

  void _rememberCookie(http.Response response) {
    // 登录/轮换会同时下发会话与 CSRF 两枚 Cookie（httpx 会把多个 Set-Cookie
    // 合并进一个头）。会话 Cookie 原样回传；CSRF 值另存，变更请求时回显到
    // X-CSRF-Token——服务端是标准 double-submit 校验。
    final raw = response.headers['set-cookie'];
    if (raw == null || raw.isEmpty) return;
    final session = RegExp(r'soapbot_session=([^;,\s]+)').firstMatch(raw)?.group(1);
    final csrf = RegExp(r'soapbot_csrf=([^;,\s]+)').firstMatch(raw)?.group(1);
    if (session != null) _cookie = 'soapbot_session=$session';
    if (csrf != null) _csrf = csrf;
  }

  Future<Account> login(String username, String password) async {
    final body = await _send('POST', '/api/accounts/login',
        body: {'username': username, 'password': password});
    final token = body['access_token'];
    if (token is String && token.isNotEmpty) _token = token;
    return Account.fromJson(body['account'] as Map<String, dynamic>);
  }

  /// 注册和登录走同一条签发路径（服务端两边都下发 `access_token`）。
  ///
  /// 这里曾经把 token 丢掉：在 app 里注册的账号之后只能走 Cookie 模式，而 Cookie
  /// 模式的变更请求全被 CSRF 拦下——批准/驳回、备注、对话、退出登录无一可用，重启
  /// app 也一样（存下的 token 是空的）。
  Future<Account> register(String invite, String username, String password) async {
    final body = await _send('POST', '/api/accounts/register',
        body: {'invite': invite, 'username': username, 'password': password});
    final token = body['access_token'];
    if (token is String && token.isNotEmpty) _token = token;
    return Account.fromJson(body['account'] as Map<String, dynamic>);
  }

  Future<Account> me() async => Account.fromJson(await _send('GET', '/api/accounts/me'));

  /// Revoke this session on the server (audit S-FE-09).
  ///
  /// Signing out used to only delete the local copies; the JWT and the session
  /// cookie stayed valid until they expired, so a copied credential outlived the
  /// "signed out" phone. The caller clears local storage either way — this request
  /// is what makes revocation real.
  Future<void> logout() async {
    await _send('POST', '/api/auth/logout');
  }

  /// Which client surfaces the deployment has on. `talk` gates the send box.
  Future<bool> talkEnabled() async {
    final body = await _send('GET', '/api/chat/surfaces');
    return body['talk'] == true;
  }

  Future<List<SessionRow>> sessions() async {
    final body = await _send('GET', '/api/chat/sessions');
    final rows = body['sessions'] as List<dynamic>? ?? const [];
    return rows.map((row) => SessionRow.fromJson(row as Map<String, dynamic>)).toList();
  }

  /// One paging mode per call — the server rejects combinations with 400.
  ///
  /// Default (`afterId: 0`) is the forward-sync contract used by the poll loop;
  /// [latest] fetches the newest page of an old session; [beforeId] is the
  /// "load earlier" cursor. The result is always ascending, plus [hasOlder].
  Future<MessagesPage> messages(
    String sessionKey, {
    int afterId = 0,
    int? beforeId,
    bool latest = false,
    int limit = 100,
  }) async {
    final params = {
      'session_key': sessionKey,
      'limit': '$limit',
      if (latest) 'latest': 'true',
      if (beforeId != null) 'before_id': '$beforeId',
      if (!latest && beforeId == null && afterId > 0) 'after_id': '$afterId',
    };
    final query = Uri(queryParameters: params).query;
    final body = await _send('GET', '/api/chat/messages?$query');
    final rows = body['messages'] as List<dynamic>? ?? const [];
    return MessagesPage(
      messages: rows.map((row) => Message.fromJson(row as Map<String, dynamic>)).toList(),
      hasOlder: body['has_older'] == true,
    );
  }

  /// Converse with the bot. The server derives the session from the authenticated
  /// account, so no key is sent — a client-named key would be a forgery primitive.
  /// [clientId] is echoed on the archived row so a lost POST answer can still find
  /// its row without matching on text.
  Future<TalkResult> talk(String content, {String clientId = ''}) async {
    final body = await _send(
      'POST',
      '/api/chat/messages',
      body: {
        'content': content,
        if (clientId.isNotEmpty) 'client_id': clientId,
      },
      timeout: _talkTimeout,
    );
    final raw = body['message'];
    return TalkResult(
      reply: body['reply'] as String? ?? '',
      message: raw is Map<String, dynamic> ? Message.fromJson(raw) : null,
    );
  }

  /// Saves a note. `delivered` is always false; the field exists so the UI can say so.
  Future<Message> note(String sessionKey, String content) async {
    final body = await _send('POST', '/api/chat/notes',
        body: {'session_key': sessionKey, 'content': content});
    return Message.fromJson(body['note'] as Map<String, dynamic>);
  }

  /// Approval events newer than [after]. The server holds a bounded ring, so the
  /// client keeps its own cursor and never assumes the whole history is present.
  Future<ApprovalFeed> approvals({int after = 0}) async {
    final body = await _send('GET', '/api/approvals/feed?after=$after');
    return ApprovalFeed.fromJson(body);
  }

  /// Decide a pending request. The session key only locates the row; authority
  /// comes from the signed-in account, never from this body.
  Future<void> decideApproval(int requestId, String kind, String sessionKey) async {
    await _send('POST', '/api/budget/$requestId/$kind',
        body: {'session_key': sessionKey, 'note': ''});
  }

  /// Decide a pending cross-class tool combination (read + egress in one turn).
  /// Only owner credentials are accepted by the server; the note is optional.
  Future<void> decideToolApproval(int requestId, String kind, {String note = ''}) async {
    await _send('POST', '/api/tool-approvals/$requestId/$kind',
        body: {'note': note});
  }
}

/// One approval event. Field names mirror the server's explicit whitelist.
class ApprovalEvent {
  const ApprovalEvent({
    required this.id,
    required this.kind,
    required this.requestId,
    required this.sessionKey,
    required this.amountMinor,
    required this.currency,
    required this.purpose,
    required this.degraded,
    this.category = 'budget',
    this.tool = '',
    this.toolClass = '',
    this.priorClass = '',
  });

  final int id;
  final String kind;
  final int requestId;
  final String sessionKey;
  final int amountMinor;
  final String currency;
  final String purpose;
  final bool degraded;
  final String category;
  final String tool;
  final String toolClass;
  final String priorClass;

  bool get isPending => kind == 'requested';

  bool get isToolCombination => category == 'tool_combination';

  /// Feed keys must include the category: both workflows number requests from 1.
  String get feedKey => '$category:$requestId';

  String get titleLabel => isToolCombination
      ? '$tool（$priorClass → $toolClass）'
      : amountLabel;

  String get statusLabel {
    switch (kind) {
      case 'approved':
        return '已批准';
      case 'denied':
        return '已驳回';
      case 'cancelled':
        return '已撤回';
      case 'expired':
        return '已过期';
      default:
        return '待审批';
    }
  }

  String get amountLabel => '${(amountMinor / 100).toStringAsFixed(2)} $currency';

  factory ApprovalEvent.fromJson(Map<String, dynamic> json) => ApprovalEvent(
        id: (json['id'] as num?)?.toInt() ?? 0,
        kind: json['kind'] as String? ?? '',
        requestId: (json['request_id'] as num?)?.toInt() ?? 0,
        sessionKey: json['session_key'] as String? ?? '',
        amountMinor: (json['amount_minor'] as num?)?.toInt() ?? 0,
        currency: json['currency'] as String? ?? 'CNY',
        purpose: json['purpose'] as String? ?? '',
        degraded: json['degraded'] == true,
        category: json['category'] as String? ?? 'budget',
        tool: json['tool'] as String? ?? '',
        toolClass: json['tool_class'] as String? ?? '',
        priorClass: json['prior_class'] as String? ?? '',
      );
}

class ApprovalFeed {
  const ApprovalFeed({required this.events, required this.cursor, required this.enabled});

  final List<ApprovalEvent> events;
  final int cursor;
  final bool enabled;

  factory ApprovalFeed.fromJson(Map<String, dynamic> json) => ApprovalFeed(
        events: (json['events'] as List<dynamic>? ?? const [])
            .map((row) => ApprovalEvent.fromJson(row as Map<String, dynamic>))
            .toList(),
        cursor: (json['cursor'] as num?)?.toInt() ?? 0,
        enabled: json['enabled'] != false,
      );
}
