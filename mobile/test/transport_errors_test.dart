// A dropped connection is a failure to show, not an exception to leak.
//
// The client's `_send` used to convert only a timeout into `ApiException`. A socket
// that closed before an answer (http.ClientException / SocketException) went up as a
// raw error: the screen's `on ApiException` handlers did not catch it, the initial
// load of a chat left `_loading = false` with no messages and no error ("这个会话还
// 没有消息"), and loading earlier history failed without telling anyone. Every other
// screen already catches whatever the client throws; these tests pin that the two
// reads of the chat screen do too.
import 'dart:convert';

import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';
import 'package:soapbot_archive/api/client.dart';
import 'package:soapbot_archive/screens/chat_screen.dart';

SessionRow _session() =>
    SessionRow.fromJson({'session_key': 'web:private:account-3', 'message_count': 0, 'last_at': 0});

ChatApi _api(Future<http.Response> Function(http.Request request) handler) =>
    ChatApi(baseUrl: 'http://test', client: MockClient(handler));

http.Response _json(Object? body) => http.Response(
      jsonEncode(body),
      200,
      headers: {'content-type': 'application/json'},
    );

void main() {
  testWidgets('a dropped link on the first load shows the reason, not an empty session',
      (tester) async {
    final api = _api((request) async {
      if (request.url.path == '/api/chat/surfaces') return _json({'talk': true});
      throw http.ClientException('Connection closed before full header was received');
    });

    await tester.pumpWidget(MaterialApp(
      home: ChatScreen(api: api, session: _session(), accountId: 3),
    ));
    await tester.pumpAndSettle();

    expect(find.text('这个会话还没有消息'), findsNothing);
    expect(find.textContaining('无法连接'), findsOneWidget);
  });

  testWidgets('a dropped link while loading earlier says so and keeps what is shown',
      (tester) async {
    var earlier = 0;
    final api = _api((request) async {
      if (request.url.path == '/api/chat/surfaces') return _json({'talk': true});
      if (request.url.queryParameters['latest'] == 'true') {
        return _json({
          'messages': [
            {'id': 5, 'session_key': 'web:private:account-3', 'role': 'user', 'content': 'newest'},
          ],
          'has_older': true,
        });
      }
      earlier += 1;
      throw http.ClientException('Connection reset by peer');
    });

    await tester.pumpWidget(MaterialApp(
      home: ChatScreen(api: api, session: _session(), accountId: 3),
    ));
    await tester.pumpAndSettle();
    expect(find.text('newest'), findsOneWidget);

    await tester.tap(find.text('加载更早的消息'));
    await tester.pumpAndSettle();

    expect(earlier, 1);
    expect(find.text('newest'), findsOneWidget);
    expect(find.textContaining('无法连接'), findsOneWidget);
    // The button is usable again, not stuck on "正在读取更早的消息…".
    expect(find.text('正在读取更早的消息…'), findsNothing);
  });

  testWidgets('a malformed row is shown as a load failure, not an empty session',
      (tester) async {
    final api = _api((request) async {
      if (request.url.path == '/api/chat/surfaces') return _json({'talk': true});
      // Decoding fails inside Message.fromJson (a cast, not an ApiException).
      return _json({
        'messages': [
          {'id': 'not-a-number', 'session_key': 'web:private:account-3', 'role': 'user'},
        ],
      });
    });

    await tester.pumpWidget(MaterialApp(
      home: ChatScreen(api: api, session: _session(), accountId: 3),
    ));
    await tester.pumpAndSettle();

    expect(find.text('这个会话还没有消息'), findsNothing);
    expect(find.text('加载失败，请稍后重试'), findsOneWidget);
  });
}
