// ChatScreen when the submit and the sync answer differently (audit round 6,
// M01 and W04 on the mobile end).
//
// A POST that answered 200 or 429 followed by a failing first sync used to mark
// the bubble failed, or leave it `sending` forever, and the poll then added the
// archived copy beside it; a note receipt used to move the read cursor and hide
// whatever the poll had not delivered yet. Driven by a scripted MockClient: each
// test chooses what every request answers, and when rows land in the archive.
import 'dart:async';
import 'dart:convert';

import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:http/http.dart' as http;
import 'package:http/testing.dart';
import 'package:soapbot_archive/api/client.dart';
import 'package:soapbot_archive/screens/chat_screen.dart';

const _talk = 'web:private:account-3';
const _notes = 'onebot11:group:1';

Map<String, dynamic> _row(
  int id,
  String content, {
  String session = _talk,
  String role = 'user',
  String? state,
  String reason = '',
  String clientId = '',
}) => {
      'id': id,
      'session_key': session,
      'role': role,
      'content': content,
      'created_at': 0,
      if (state != null) 'state': state,
      'reason': reason,
      if (clientId.isNotEmpty) 'client_id': clientId,
    };

http.Response _json(Object? body, [int status = 200]) => http.Response(
      jsonEncode(body),
      status,
      headers: {'content-type': 'application/json'},
    );

typedef _Answer = Future<http.Response> Function();

/// The server as a script: the archive is whatever a test has put in it, and each
/// request is answered by the next answer of its kind, run when the request
/// arrives — so a test can hold one open with a Completer, or fail it the way a
/// socket does, and choose what lands first.
class _Server {
  final archive = <Map<String, dynamic>>[];

  /// Forward reads (`after_id`). When none are scripted, the archive answers.
  final reads = <_Answer>[];

  /// Talk POSTs.
  final talks = <_Answer>[];

  /// Note POSTs.
  final notes = <_Answer>[];
  int talkPosts = 0;
  int notePosts = 0;
  Map<String, dynamic>? lastTalkBody;

  Future<http.Response> handle(http.Request request) async {
    final path = request.url.path;
    if (path == '/api/chat/surfaces') return _json({'talk': true});
    if (path == '/api/chat/messages' && request.method == 'GET') {
      final query = request.url.queryParameters;
      if (query['latest'] == 'true') {
        return _json({'messages': archive, 'has_older': false});
      }
      if (reads.isNotEmpty) return reads.removeAt(0)();
      final after = int.parse(query['after_id'] ?? '0');
      return _json({
        'messages': archive.where((row) => (row['id'] as int) > after).toList(),
      });
    }
    if (path == '/api/chat/messages' && request.method == 'POST') {
      talkPosts += 1;
      lastTalkBody = jsonDecode(request.body) as Map<String, dynamic>;
      return talks.removeAt(0)();
    }
    if (path == '/api/chat/notes') {
      notePosts += 1;
      return notes.removeAt(0)();
    }
    throw StateError('unexpected request: ${request.method} $path');
  }
}

Future<_Server> _open(
  WidgetTester tester, {
  String session = _talk,
  List<Map<String, dynamic>> archived = const [],
}) async {
  final server = _Server()..archive.addAll(archived);
  final api = ChatApi(baseUrl: 'http://test', client: MockClient(server.handle));
  await tester.pumpWidget(MaterialApp(
    home: ChatScreen(
      api: api,
      session: SessionRow.fromJson({'session_key': session, 'message_count': 0, 'last_at': 0}),
      accountId: 3,
    ),
  ));
  await tester.pumpAndSettle();
  return server;
}

Future<void> _send(WidgetTester tester, String text) async {
  await tester.enterText(find.byType(TextField), text);
  await tester.tap(find.byIcon(Icons.send));
  await tester.pumpAndSettle();
}

/// Submit a note through the sheet, leaving the request in flight.
Future<void> _submitNote(WidgetTester tester, String text) async {
  await tester.tap(find.text('写一条备注'));
  await tester.pumpAndSettle();
  await tester.enterText(find.byType(TextField), text);
  await tester.tap(find.text('保存备注'));
  await tester.pumpAndSettle();
}

/// Let one poll tick run and finish.
Future<void> _poll(WidgetTester tester) async {
  await tester.pump(const Duration(seconds: 2));
  await tester.pumpAndSettle();
}

void main() {
  group('ChatScreen talk: the POST answer is not the sync result (M01)', () {
    testWidgets('an accepted message is not marked failed when the first sync fails, and shows once', (tester) async {
      final server = await _open(tester);
      server.talks.add(() async => _json({'reply': 'pong', 'session_key': _talk}));
      // The first forward read after the POST fails; later ones answer from the archive.
      server.reads.add(() async => _json({'detail': 'bot runtime is not initialised'}, 503));

      await _send(tester, 'hello');

      // The POST was accepted: the read failing is not the message failing.
      expect(server.talkPosts, 1);
      expect(find.text('hello'), findsOneWidget);
      expect(find.text('发送失败'), findsNothing);
      expect(find.text('发送中'), findsNothing);

      // The archive now holds the turn; the next poll replays it from the cursor.
      server.archive.addAll([_row(10, 'hello'), _row(11, 'pong', role: 'assistant')]);
      await _poll(tester);

      expect(find.text('hello'), findsOneWidget);
      expect(find.text('pong'), findsOneWidget);
      expect(find.text('发送失败'), findsNothing);
      expect(server.talkPosts, 1);
    });

    testWidgets('a refused message keeps its reason, and is replaced by the archived rejected row', (tester) async {
      final server = await _open(tester);
      server.talks.add(() async => _json({'detail': 'abuse_rate_limited'}, 429));
      server.reads.add(() async => _json({'detail': 'bot runtime is not initialised'}, 503));

      await _send(tester, 'hello');

      // The refusal is known from the POST itself; it must not wait on the read.
      expect(find.text('hello'), findsOneWidget);
      expect(find.text('被拒绝 (abuse_rate_limited)'), findsOneWidget);
      expect(find.text('发送中'), findsNothing);

      server.archive.add(_row(10, 'hello', state: 'rejected', reason: 'abuse_rate_limited'));
      await _poll(tester);

      expect(find.text('hello'), findsOneWidget);
      expect(find.text('被拒绝 (abuse_rate_limited)'), findsOneWidget);
      expect(server.talkPosts, 1);
    });

    testWidgets('a refusal whose rejected row an in-flight poll delivered before the 429 shows once', (tester) async {
      final server = await _open(tester);
      final pollReply = Completer<http.Response>();
      final postReply = Completer<http.Response>();
      server.reads.add(() => pollReply.future);
      server.talks.add(() => postReply.future);

      // A poll tick is already on the wire when the user sends.
      await tester.pump(const Duration(seconds: 2));
      await tester.enterText(find.byType(TextField), 'nope');
      await tester.tap(find.byIcon(Icons.send));
      await tester.pump();
      expect(find.text('发送中'), findsOneWidget);

      // The server archives the rejected row before it raises the 429, so the
      // earlier poll can bring that row back before the POST answers.
      pollReply.complete(_json({
        'messages': [_row(10, 'nope', state: 'rejected', reason: 'abuse_rate_limited')],
      }));
      await tester.pump();
      postReply.complete(_json({'detail': 'abuse_rate_limited'}, 429));
      await tester.pumpAndSettle();

      expect(find.text('nope'), findsOneWidget);
      expect(find.text('被拒绝 (abuse_rate_limited)'), findsOneWidget);
      expect(find.text('发送中'), findsNothing);
      expect(server.talkPosts, 1);
    });

    testWidgets('two sends of the same text each give way to their own archived row', (tester) async {
      final server = await _open(tester);
      server.talks.addAll([
        () async => _json({'reply': 'ok'}),
        () async => _json({'reply': 'ok'}),
      ]);

      await _send(tester, 'same');
      await _send(tester, 'same');
      expect(find.text('same'), findsNWidgets(2));

      server.archive.addAll([_row(10, 'same'), _row(11, 'same')]);
      await _poll(tester);

      expect(find.text('same'), findsNWidgets(2));
      expect(find.text('发送中'), findsNothing);
      expect(server.talkPosts, 2);
    });

    testWidgets('the receipt swaps the bubble for its archived row without moving the read position', (tester) async {
      final server = await _open(tester);
      server.talks.add(() async => _json({
            'reply': 'ok',
            'session_key': _talk,
            'message': _row(12, 'hi'),
          }));

      await _send(tester, 'hi');

      // The receipt is server row 12; the read is still at 0, so row 11 is still owed.
      expect(find.text('hi'), findsOneWidget);
      expect(find.text('发送中'), findsNothing);

      server.archive.addAll([_row(11, 'earlier'), _row(12, 'hi')]);
      await _poll(tester);

      expect(find.text('earlier'), findsOneWidget);
      expect(find.text('hi'), findsOneWidget);
      expect(
        tester.getTopLeft(find.text('earlier')).dy,
        lessThan(tester.getTopLeft(find.text('hi')).dy),
      );
    });

    testWidgets('R2: a lost POST answer does not leave a failed bubble beside the archived row', (tester) async {
      final server = await _open(tester);
      server.talks.add(() async {
        final clientId = server.lastTalkBody!['client_id'] as String;
        server.archive.add(_row(10, 'lost', clientId: clientId));
        throw Exception('socket closed');
      });

      await _send(tester, 'lost');

      expect(server.talkPosts, 1);
      expect(find.text('lost'), findsOneWidget);
      expect(find.text('发送失败'), findsNothing);
      expect(find.text('结果待确认'), findsNothing);
    });

    testWidgets('R2: a timeout shows unconfirmed, and the row clears it later by client id', (tester) async {
      final server = await _open(tester);
      server.talks.add(() async => throw Exception('socket closed'));

      await _send(tester, 'maybe');
      final clientId = server.lastTalkBody!['client_id'] as String;
      expect(clientId, isNotEmpty);
      expect(find.text('maybe'), findsOneWidget);
      expect(find.text('结果待确认'), findsOneWidget);
      expect(find.text('发送失败'), findsNothing);

      server.archive.add(_row(11, 'maybe', clientId: clientId));
      await _poll(tester);

      expect(find.text('maybe'), findsOneWidget);
      expect(find.text('结果待确认'), findsNothing);
    });

    testWidgets('R2: two unconfirmed same-text sends reconcile by client id', (tester) async {
      final server = await _open(tester);
      server.talks.addAll([
        () async => throw Exception('socket closed'),
        () async => throw Exception('socket closed'),
      ]);

      await _send(tester, 'same');
      final firstId = server.lastTalkBody!['client_id'] as String;
      await _send(tester, 'same');
      final secondId = server.lastTalkBody!['client_id'] as String;
      expect(firstId, isNot(secondId));
      expect(find.text('结果待确认'), findsNWidgets(2));

      // Only the second send's row has arrived: it clears the second bubble.
      server.archive.add(_row(11, 'same', clientId: secondId));
      await _poll(tester);
      expect(find.text('same'), findsNWidgets(2));
      expect(find.text('结果待确认'), findsOneWidget);

      server.archive.add(_row(12, 'same', clientId: firstId));
      await _poll(tester);
      expect(find.text('same'), findsNWidgets(2));
      expect(find.text('结果待确认'), findsNothing);
    });

    testWidgets('R2: a 408 from an intermediary is a lost outcome, not a refusal', (tester) async {
      final server = await _open(tester);
      server.talks.add(() async => _json({'detail': 'request timeout'}, 408));

      await _send(tester, 'slow');

      expect(find.text('结果待确认'), findsOneWidget);
      expect(find.text('发送失败'), findsNothing);
    });

    testWidgets('R2: an unconfirmed send turns into a failure once the grace passes with no row', (tester) async {
      final server = await _open(tester);
      server.talks.add(() async => throw Exception('socket closed'));

      await _send(tester, 'maybe');
      expect(find.text('结果待确认'), findsOneWidget);

      // Sixty seconds of polls read the tail; none brings a row for this send.
      await tester.pump(const Duration(seconds: 61));
      await tester.pumpAndSettle();

      expect(find.text('maybe'), findsOneWidget);
      expect(find.text('发送失败'), findsOneWidget);
      expect(find.text('结果待确认'), findsNothing);
    });

    testWidgets('R2: a row that lands inside the grace ends the wait', (tester) async {
      final server = await _open(tester);
      server.talks.add(() async => throw Exception('socket closed'));

      await _send(tester, 'maybe');
      final clientId = server.lastTalkBody!['client_id'] as String;
      server.archive.add(_row(11, 'maybe', clientId: clientId));
      await _poll(tester);
      expect(find.text('结果待确认'), findsNothing);

      await tester.pump(const Duration(seconds: 61));
      await tester.pumpAndSettle();

      expect(find.text('maybe'), findsOneWidget);
      expect(find.text('发送失败'), findsNothing);
    });
  });

  testWidgets('R4: an earlier row loaded during a pending send stays before the bubble', (tester) async {
    final talk = Completer<http.Response>();
    final api = ChatApi(
      baseUrl: 'http://test',
      client: MockClient((request) async {
        if (request.url.path == '/api/chat/surfaces') return _json({'talk': true});
        if (request.url.path == '/api/chat/messages' && request.method == 'GET') {
          if (request.url.queryParameters.containsKey('before_id')) {
            return _json({'messages': [_row(9, 'older')], 'has_older': false});
          }
          return _json({'messages': [_row(10, 'base')], 'has_older': true});
        }
        if (request.url.path == '/api/chat/messages' && request.method == 'POST') {
          return talk.future;
        }
        return _json({});
      }),
    );
    final session = SessionRow.fromJson({
      'session_key': _talk,
      'message_count': 0,
      'last_at': 0,
    });
    await tester.pumpWidget(MaterialApp(
      home: ChatScreen(api: api, session: session, accountId: 3),
    ));
    await tester.pumpAndSettle();

    await tester.enterText(find.byType(TextField), 'sending');
    await tester.tap(find.byIcon(Icons.send));
    await tester.pump();
    await tester.tap(find.text('加载更早的消息'));
    await tester.pumpAndSettle();

    expect(
      tester.getTopLeft(find.text('older')).dy,
      lessThan(tester.getTopLeft(find.text('base')).dy),
    );
    expect(
      tester.getTopLeft(find.text('base')).dy,
      lessThan(tester.getTopLeft(find.text('sending')).dy),
    );
    talk.complete(_json({'reply': 'ok'}));
    await tester.pumpAndSettle();
  });

  group('ChatScreen notes: the receipt is not the read position (W04)', () {
    testWidgets('a note the poll already delivered is not shown twice by its receipt', (tester) async {
      final server = await _open(tester, session: _notes, archived: [_row(10, 'base', session: _notes)]);
      final receipt = Completer<http.Response>();
      server.notes.add(() => receipt.future);

      await _submitNote(tester, 'memo');
      expect(server.notePosts, 1);

      server.archive.add(_row(11, 'memo', session: _notes, role: 'note'));
      await _poll(tester);
      expect(find.text('memo'), findsOneWidget);

      receipt.complete(_json({
        'note': _row(11, 'memo', session: _notes, role: 'note'),
        'delivered': false,
      }));
      await tester.pumpAndSettle();

      expect(find.text('memo'), findsOneWidget);
    });

    testWidgets('a receipt ahead of the read does not hide the rows in between', (tester) async {
      final server = await _open(tester, session: _notes, archived: [_row(10, 'base', session: _notes)]);
      server.notes.add(() async => _json({
            'note': _row(12, 'later', session: _notes, role: 'note'),
            'delivered': false,
          }));

      await _submitNote(tester, 'later');
      expect(find.text('later'), findsOneWidget);

      // Row 11 was archived just before the note; the poll had not delivered it yet.
      server.archive.addAll([
        _row(11, 'middle', session: _notes),
        _row(12, 'later', session: _notes, role: 'note'),
      ]);
      await _poll(tester);

      expect(find.text('middle'), findsOneWidget);
      expect(find.text('later'), findsOneWidget);
      expect(
        tester.getTopLeft(find.text('base')).dy,
        lessThan(tester.getTopLeft(find.text('middle')).dy),
      );
      expect(
        tester.getTopLeft(find.text('middle')).dy,
        lessThan(tester.getTopLeft(find.text('later')).dy),
      );
    });
  });

  group('ChatScreen notes: a failed save is not a lost note (W02)', () {
    testWidgets('a note whose save fails comes back in its sheet', (tester) async {
      final server = await _open(tester, session: _notes, archived: [_row(10, 'base', session: _notes)]);
      server.notes.add(() async => _json({'detail': 'note content is empty or too long'}, 400));

      await _submitNote(tester, 'retry-text');
      await tester.pumpAndSettle();

      // The sheet is back with the text in it; saving from there retries the note.
      final field = tester.widget<TextField>(find.byType(TextField));
      expect(field.controller?.text, 'retry-text');
      server.notes.add(() async => _json({
            'note': _row(11, 'retry-text', session: _notes, role: 'note'),
            'delivered': false,
          }));
      await tester.tap(find.text('保存备注'));
      await tester.pumpAndSettle();

      expect(find.text('retry-text'), findsOneWidget);
      expect(find.byType(TextField), findsNothing);
      expect(server.notePosts, 2);
    });

    testWidgets('a note that reached the archive despite the failed request is not offered again', (tester) async {
      final server = await _open(tester, session: _notes, archived: [_row(10, 'base', session: _notes)]);
      server.notes.add(() async => _json({'detail': 'bad gateway'}, 502));
      // The check after the failure finds the note already archived.
      server.reads.add(() async => _json({
            'messages': [_row(11, 'maybe', session: _notes, role: 'note')],
          }));

      await _submitNote(tester, 'maybe');
      await tester.pumpAndSettle();

      expect(find.byType(TextField), findsNothing);
      expect(find.text('maybe'), findsOneWidget);
      expect(server.notePosts, 1);
    });
  });

  testWidgets('a raw transport failure on the poll is swallowed and the next tick replays', (tester) async {
    final server = await _open(tester);
    // Raised while the request is being served, the way a socket error is.
    server.reads.add(() async => throw Exception('socket closed'));

    await _poll(tester);
    expect(find.text('socket closed'), findsNothing);

    server.archive.add(_row(10, 'after the blip'));
    await _poll(tester);
    expect(find.text('after the blip'), findsOneWidget);
  });
}
