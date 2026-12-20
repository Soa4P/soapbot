import 'package:flutter/material.dart';
import 'package:flutter_secure_storage/flutter_secure_storage.dart';

import 'api/client.dart';
import 'screens/login_screen.dart';
import 'screens/sessions_screen.dart';
import 'theme.dart';

/// Base URL of the panel. Override at build time:
/// `flutter build apk --dart-define=SOAPBOT_BASE_URL=https://example.com`
const baseUrl = String.fromEnvironment('SOAPBOT_BASE_URL', defaultValue: 'http://127.0.0.1:16700');

void main() => runApp(const SoapbotArchiveApp());

class SoapbotArchiveApp extends StatefulWidget {
  const SoapbotArchiveApp({super.key});

  @override
  State<SoapbotArchiveApp> createState() => _SoapbotArchiveAppState();
}

class _SoapbotArchiveAppState extends State<SoapbotArchiveApp> {
  static const _storage = FlutterSecureStorage();
  static const _cookieKey = 'soapbot.session';
  static const _csrfKey = 'soapbot.csrf';
  static const _tokenKey = 'soapbot.token';

  final _api = ChatApi(baseUrl: baseUrl);
  Account? _account;
  bool _restoring = true;

  @override
  void initState() {
    super.initState();
    _restore();
  }

  /// A stored cookie is a hint, not a login: it is verified against `/me` so a
  /// revoked account lands on the form instead of an empty list.
  Future<void> _restore() async {
    try {
      final cookie = await _storage.read(key: _cookieKey);
      final token = await _storage.read(key: _tokenKey);
      // Either carrier is enough: a session is a cookie and/or a bearer token, and the
      // register path now stores the token like login does.
      if ((cookie != null && cookie.isNotEmpty) || (token != null && token.isNotEmpty)) {
        _api.restoreCookie(cookie);
        _api.restoreCsrf(await _storage.read(key: _csrfKey));
        _api.restoreToken(token);
        final account = await _api.me();
        if (mounted) setState(() => _account = account);
      }
    } catch (error) {
      // Only the server saying so ends the session. Every other failure — a timeout,
      // a connection refused during a restart, a proxy's error page — used to delete
      // the stored session too, so opening the app on a flaky network signed the
      // operator out for good. The copies stay; the next launch verifies them again.
      if (!sessionRejected(error)) {
        // The stored copies stay, but the in-memory client must not keep using them:
        // the login form is showing, and a sign-in that does not return a new token
        // would otherwise carry the old one into storage.
        _api.restoreCookie(null);
        _api.restoreCsrf(null);
        _api.restoreToken(null);
        return;
      }
      await _storage.delete(key: _cookieKey);
      await _storage.delete(key: _csrfKey);
      // A rejected /me means the session is dead; the Bearer token is dead with it
      // (audit S-FE-09). Leaving it in secure storage let the next launch retry with
      // a credential that is already invalid, and any backup of the phone kept it.
      await _storage.delete(key: _tokenKey);
      _api.restoreCookie(null);
      _api.restoreCsrf(null);
      _api.restoreToken(null);
    } finally {
      if (mounted) setState(() => _restoring = false);
    }
  }

  Future<void> _signedIn(Account account) async {
    final cookie = _api.cookie;
    if (cookie != null) await _storage.write(key: _cookieKey, value: cookie);
    final csrf = _api.csrf;
    if (csrf != null) {
      await _storage.write(key: _csrfKey, value: csrf);
    } else {
      await _storage.delete(key: _csrfKey);
    }
    final token = _api.token;
    if (token != null) {
      await _storage.write(key: _tokenKey, value: token);
    } else {
      await _storage.delete(key: _tokenKey);
    }
    if (mounted) setState(() => _account = account);
  }

  Future<void> _signOut() async {
    // Revoke first, then forget locally (audit S-FE-09). Best effort: a phone with no
    // network must still be able to sign out of this app — the local copies are gone
    // either way, and the token expires on its own.
    try {
      await _api.logout();
    } catch (_) {
      // degraded: the server may be unreachable; local sign-out continues.
    }
    await _storage.delete(key: _cookieKey);
    await _storage.delete(key: _csrfKey);
    await _storage.delete(key: _tokenKey);
    _api.restoreCookie(null);
    _api.restoreCsrf(null);
    _api.restoreToken(null);
    if (mounted) setState(() => _account = null);
  }

  @override
  Widget build(BuildContext context) {
    return MaterialApp(
      title: 'Soapbot 存档',
      debugShowCheckedModeBanner: false,
      theme: buildTheme(),
      home: _restoring
          ? const Scaffold(body: Center(child: CircularProgressIndicator()))
          : _account == null
              ? LoginScreen(api: _api, onSignedIn: _signedIn)
              : SessionsScreen(
                  api: _api,
                  accountId: _account!.id,
                  // The approval feed is an owner-only read (the server answers 403 to
                  // anyone else). A member who is offered the button gets a screen that
                  // polls a refusal every five seconds.
                  canApprove: _account!.role == 'owner',
                  onSignOut: _signOut,
                ),
    );
  }
}
