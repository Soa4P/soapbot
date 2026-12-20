// What the app does when a request settles after the moment it belonged to, and when
// it fails in ways other than "the server said no".
//
// Driven by a MockClient with canned status codes, through the real client and the real
// widget trees. The clock is the test clock: timers here are the screens' own.
import 'dart:async';
import 'dart:convert';

import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';
import 'package:soapbot_archive/api/client.dart';
import 'package:soapbot_archive/screens/approvals_screen.dart';
import 'package:soapbot_archive/screens/login_screen.dart';
import 'package:soapbot_archive/screens/sessions_screen.dart';

typedef _Answer = FutureOr<http.Response> Function(http.Request request);

ChatApi _api(_Answer answer) {
  return ChatApi(
    baseUrl: 'http://test',
    client: MockClient((request) async => answer(request)),
  );
}

http.Response _json(Object? body, {int status = 200, Map<String, String> headers = const {}}) {
  return http.Response(jsonEncode(body), status, headers: {
    'content-type': 'application/json',
    ...headers,
  });
}

const _account = {'id': 1, 'username': 'u', 'role': 'owner'};

/// What the note endpoint answers: the archived row plus whether it was delivered.
const _noteAnswer = {
  'note': {'id': 1, 'session_key': 'onebot11:group:1', 'role': 'note', 'content': 'x'},
  'delivered': false,
};

/// One feed event. `kind` is the request's state; `requested` is what waits for a tap.
Map<String, dynamic> _event(int id, int requestId, String kind) => {
      'id': id,
      'kind': kind,
      'request_id': requestId,
      'session_key': 'qq:group:1',
      'amount_minor': 1200,
      'currency': 'CNY',
      'purpose': 'lunch',
    };

const _oneRow = {
  'sessions': [
    {'session_key': 'onebot11:group:1', 'message_count': 2, 'last_at': 0},
  ],
  'scope': 'owner',
};

void main() {
  group('ChatApi session credentials', () {
    test('注册和登录一样留下 Bearer，之后的变更请求不再走 Cookie', () async {
      final captured = <http.Request>[];
      final api = _api((request) {
        captured.add(request);
        if (request.url.path == '/api/accounts/register') {
          return _json({
            'account': _account,
            'access_token': 'jwt-from-register',
          }, headers: {
            'set-cookie': 'soapbot_session=abc; HttpOnly; Path=/, soapbot_csrf=tok; Path=/',
          });
        }
        return _json(_noteAnswer);
      });

      await api.register('INVITE-CODE', 'u', 'password');
      // 丢弃这个 token 的后果：只能走 Cookie 模式，而服务端的 double-submit 要的是
      // 请求自带的 csrf Cookie，带不上就每个变更请求都 403。
      expect(api.token, 'jwt-from-register');

      await api.note('onebot11:group:1', '备忘');
      final note = captured.last;
      expect(note.headers['Authorization'], 'Bearer jwt-from-register');
      expect(note.headers['Cookie'], isNull);
    });

    test('没有 Bearer 时，Cookie 模式把会话与 csrf 两枚 Cookie 都带上', () async {
      http.Request? captured;
      final api = _api((request) {
        captured = request;
        return _json(_noteAnswer);
      })
        ..restoreCookie('soapbot_session=abc')
        ..restoreCsrf('tok123');

      await api.note('onebot11:group:1', '备忘');

      // 服务端比较的是「请求里的 soapbot_csrf Cookie」和 X-CSRF-Token 头。
      expect(captured!.headers['Cookie'], 'soapbot_session=abc; soapbot_csrf=tok123');
      expect(captured!.headers['X-CSRF-Token'], 'tok123');
      expect(captured!.headers['Authorization'], isNull);
    });
  });

  group('ChatApi error bodies', () {
    test('代理返回的 HTML 错误页是一条 ApiException，不是 FormatException', () async {
      final api = _api((_) => http.Response('<html>502 Bad Gateway</html>', 502));

      expect(
        api.sessions(),
        throwsA(isA<ApiException>().having((err) => err.status, 'status', 502)),
      );
    });

    test('a 200 that is not JSON is an empty answer rather than a crash', () async {
      final api = _api((_) => http.Response('<html>captive portal</html>', 200));
      expect(await api.talkEnabled(), isFalse);
    });

    test('only the server saying so marks a session dead', () {
      expect(sessionRejected(ApiException(401, 'unauthorized')), isTrue);
      // 403 是权限不足（成员读所有者审批流等），不是会话失效：清存储等于一次拒绝就登出。
      expect(sessionRejected(ApiException(403, 'forbidden')), isFalse);
      // 弱网下打开 app：这些都不该把存下的会话清掉。
      expect(sessionRejected(ApiException(0, '请求超时，请检查网络后重试')), isFalse);
      expect(sessionRejected(ApiException(502, 'HTTP 502')), isFalse);
      expect(sessionRejected(Exception('Socket closed')), isFalse);
    });
  });

  group('SessionsScreen', () {
    testWidgets('后台刷新失败时，已读到的会话列表留在屏幕上', (tester) async {
      var reads = 0;
      final api = _api((request) {
        reads += 1;
        if (reads == 1) return _json(_oneRow);
        return _json({'detail': 'upstream connect error'}, status: 502);
      });
      await tester.pumpWidget(MaterialApp(
        home: SessionsScreen(api: api, accountId: 1, canApprove: true, onSignOut: () {}),
      ));
      await tester.pumpAndSettle();
      expect(find.text('群 1'), findsOneWidget);

      // 三十秒一次的后台刷新。它曾经把 Future 换掉：列表先变成转圈，失败后整屏
      // 只剩「读取失败」。
      await tester.pump(const Duration(seconds: 31));
      await tester.pumpAndSettle();

      expect(reads, 2);
      expect(find.text('群 1'), findsOneWidget);
      expect(find.textContaining('upstream connect error'), findsOneWidget);
    });

    testWidgets('成员账号不显示审批入口', (tester) async {
      final api = _api((_) => _json(_oneRow));
      await tester.pumpWidget(MaterialApp(
        home: SessionsScreen(api: api, accountId: 1, canApprove: false, onSignOut: () {}),
      ));
      await tester.pumpAndSettle();

      // 服务端对非所有者答 403；给出按钮等于给出一个每五秒吃一次拒绝的页面。
      expect(find.byIcon(Icons.fact_check_outlined), findsNothing);
      expect(find.byIcon(Icons.logout), findsOneWidget);
    });
  });

  group('ApprovalsScreen', () {
    testWidgets('决定失败的原因不会被下一次轮询抹掉', (tester) async {
      final api = _api((request) {
        if (request.method == 'POST') {
          return _json({'detail': 'a second approver is required'}, status: 403);
        }
        return _json({
          'events': [_event(1, 7, 'requested')],
          'cursor': 1,
          'enabled': true,
        });
      });
      await tester.pumpWidget(MaterialApp(home: ApprovalsScreen(api: api)));
      await tester.pumpAndSettle();

      await tester.tap(find.text('批准'));
      await tester.pumpAndSettle();
      expect(find.textContaining('a second approver is required'), findsOneWidget);

      // 轮询成功曾经把 `_error` 置空，五秒内这条原因就消失了。
      await tester.pump(const Duration(seconds: 6));
      await tester.pumpAndSettle();

      expect(find.textContaining('a second approver is required'), findsOneWidget);
      // 直到操作者处理它为止。
      await tester.tap(find.byTooltip('知道了'));
      await tester.pumpAndSettle();
      expect(find.textContaining('a second approver is required'), findsNothing);
    });

    testWidgets('没有权限时停止轮询，而不是每五秒吃一次 403', (tester) async {
      var reads = 0;
      final api = _api((_) {
        reads += 1;
        return _json({'detail': 'approval feed requires owner'}, status: 403);
      });
      await tester.pumpWidget(MaterialApp(home: ApprovalsScreen(api: api)));
      await tester.pumpAndSettle();
      expect(reads, 1);

      await tester.pump(const Duration(seconds: 21));
      await tester.pumpAndSettle();

      // 每次拒绝在服务端都会落一条审计行。
      expect(reads, 1);
      expect(find.textContaining('approval feed requires owner'), findsOneWidget);
      expect(find.text('还没有审批事件'), findsNothing);
    });

    testWidgets('审批流未启用时如实说明，不显示「还没有审批事件」', (tester) async {
      var reads = 0;
      final api = _api((_) {
        reads += 1;
        return _json({'events': <dynamic>[], 'cursor': 0, 'enabled': false});
      });
      await tester.pumpWidget(MaterialApp(home: ApprovalsScreen(api: api)));
      await tester.pumpAndSettle();
      await tester.pump(const Duration(seconds: 11));
      await tester.pumpAndSettle();

      expect(reads, 1);
      expect(find.text('审批流未启用。'), findsOneWidget);
      expect(find.text('还没有审批事件'), findsNothing);
    });

    testWidgets('服务端重启后游标回退，重启前的旧行不再压在新行上面', (tester) async {
      var reads = 0;
      final api = _api((_) {
        reads += 1;
        if (reads == 1) {
          return _json({
            'events': [_event(900, 50, 'approved')],
            'cursor': 900,
            'enabled': true,
          });
        }
        // 重启后事件 id 从头计数，cursor 比客户端手里的小。
        return _json({
          'events': [_event(1, 1, 'pending')],
          'cursor': 1,
          'enabled': true,
        });
      });
      await tester.pumpWidget(MaterialApp(home: ApprovalsScreen(api: api)));
      await tester.pumpAndSettle();
      expect(find.text('#50'), findsOneWidget);

      await tester.pump(const Duration(seconds: 6));
      await tester.pumpAndSettle();

      expect(find.text('#1'), findsOneWidget);
      expect(find.text('#50'), findsNothing);
    });

    testWidgets('轮询在途时作出的决定，在该轮询结束后仍会立刻再刷新一次', (tester) async {
      // 决定发出的那一刻若正有一次轮询在途（它发出时决定还没提交），`_poll` 的
      // 「忙则返回」曾把决定后的刷新丢掉：被批的行继续显示待批，五秒内可以重复提交。
      final feeds = <Completer<http.Response>>[];
      final decide = Completer<http.Response>();
      var reads = 0;
      final api = _api((request) {
        if (request.url.path == '/api/approvals/feed') {
          reads += 1;
          if (reads == 1) {
            return _json({
              'events': [_event(1, 7, 'requested')],
              'cursor': 1,
              'enabled': true,
            });
          }
          final next = Completer<http.Response>();
          feeds.add(next);
          return next.future;
        }
        return decide.future;
      });
      await tester.pumpWidget(MaterialApp(home: ApprovalsScreen(api: api)));
      await tester.pumpAndSettle();
      expect(find.text('待审批'), findsOneWidget);

      await tester.tap(find.text('批准'));
      await tester.pump();
      // 计时器触发第二次轮询，它还没有答案。
      await tester.pump(const Duration(seconds: 5));
      expect(feeds, hasLength(1));

      // 决定先完成：它请求的刷新因轮询在途被记下，等当前轮询结束补发。
      decide.complete(_json({'ok': true}));
      await tester.pump();
      feeds[0].complete(_json({'events': <dynamic>[], 'cursor': 1, 'enabled': true}));
      await tester.pump();

      // 补发的轮询立刻发出，带着决定发布的事件。
      expect(feeds, hasLength(2));
      feeds[1].complete(_json({
        'events': [_event(2, 7, 'approved')],
        'cursor': 2,
        'enabled': true,
      }));
      await tester.pumpAndSettle();

      expect(find.text('已批准'), findsOneWidget);
      expect(find.text('待审批'), findsNothing);
    });

    testWidgets('被拒绝后可以重试，不会永久停在「看不到审批流」', (tester) async {
      var reads = 0;
      final api = _api((_) {
        reads += 1;
        if (reads == 1) {
          return _json({'detail': 'not ready yet'}, status: 404);
        }
        return _json({'events': <dynamic>[], 'cursor': 0, 'enabled': true});
      });
      await tester.pumpWidget(MaterialApp(home: ApprovalsScreen(api: api)));
      await tester.pumpAndSettle();
      expect(find.textContaining('not ready yet'), findsOneWidget);

      // 服务端升级期间的 404 是暂时的：重试按钮恢复轮询。
      await tester.tap(find.text('重试'));
      await tester.pumpAndSettle();
      expect(reads, 2);
      expect(find.text('还没有审批事件'), findsOneWidget);
    });
  });

  group('LoginScreen', () {
    testWidgets('在途时再按一次回车不会发出第二次登录', (tester) async {
      final answer = Completer<http.Response>();
      var logins = 0;
      final api = _api((request) {
        logins += 1;
        return answer.future;
      });
      await tester.pumpWidget(MaterialApp(
        home: LoginScreen(api: api, onSignedIn: (_) {}),
      ));
      await tester.enterText(find.byType(TextField).at(0), 'alice');
      await tester.enterText(find.byType(TextField).at(1), 'correct horse battery');

      await tester.testTextInput.receiveAction(TextInputAction.done);
      await tester.pump();
      expect(logins, 1);

      // Submitting with the keyboard lets go of the field, as on a phone; the user
      // taps it again and presses Enter a second time while the first request hangs.
      // The button is disabled meanwhile; the keyboard path was not.
      await tester.tap(find.byType(TextField).at(1));
      await tester.pump();
      await tester.testTextInput.receiveAction(TextInputAction.done);
      await tester.pump();
      expect(logins, 1);

      answer.complete(_json({'account': _account, 'access_token': 'jwt'}));
      // Not `pumpAndSettle`: the form stays busy until the app replaces it with the
      // session list, and its spinner never settles on its own.
      await tester.pump();
      await tester.pump(const Duration(milliseconds: 50));
      expect(logins, 1);
    });
  });
}
