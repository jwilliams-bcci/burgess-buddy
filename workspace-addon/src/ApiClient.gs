/**
 * Authenticated HTTP client for BurgessApi (/api/workspace-addon/*).
 * Uses Google Apps Script's OpenID Connect identity token (ScriptApp.getIdentityToken())
 * so BurgessApi can verify the @burgess-inc.com caller without any separate login.
 */

/**
 * Performs an authenticated JSON request to BurgessApi.
 *
 * @param {string} path Relative path such as '/me' or '/ask'.
 * @param {string} method HTTP method ('get' or 'post').
 * @param {Object=} payload Optional JSON request body.
 * @return {{ok: boolean, status: number, data: Object|null, error: string|null}}
 */
function callBurgessApi(path, method, payload) {
  var idToken = ScriptApp.getIdentityToken();
  if (!idToken) {
    return {
      ok: false,
      status: 401,
      data: null,
      error: 'Unable to obtain Google identity token. Ensure openid and userinfo.email scopes are authorized.'
    };
  }

  var url = getApiBaseUrl() + path;
  var options = {
    method: (method || 'get').toLowerCase(),
    contentType: 'application/json',
    muteHttpExceptions: true,
    headers: {
      Authorization: 'Bearer ' + idToken,
      Accept: 'application/json'
    }
  };

  if (payload !== undefined && payload !== null) {
    options.payload = JSON.stringify(payload);
  }

  try {
    var response = UrlFetchApp.fetch(url, options);
    var statusCode = response.getResponseCode();
    var rawText = response.getContentText() || '';
    var parsed = null;

    if (rawText) {
      try {
        parsed = JSON.parse(rawText);
      } catch (parseErr) {
        parsed = null;
      }
    }

    if (statusCode >= 200 && statusCode < 300) {
      return {
        ok: true,
        status: statusCode,
        data: parsed,
        error: null
      };
    }

    var serverMessage = (parsed && (parsed.message || parsed.detail || parsed.title))
      ? (parsed.message || parsed.detail || parsed.title)
      : ('HTTP ' + statusCode + (rawText ? ': ' + rawText.substring(0, 200) : ''));

    return {
      ok: false,
      status: statusCode,
      data: parsed,
      error: serverMessage
    };
  } catch (err) {
    return {
      ok: false,
      status: 0,
      data: null,
      error: 'Could not reach BurgessApi (' + err.message + ').'
    };
  }
}

/**
 * Calls GET /api/workspace-addon/me to verify identity and fetch granted AI skills.
 * @return {{ok: boolean, status: number, data: Object|null, error: string|null}}
 */
function fetchCurrentBuddyUser() {
  return callBurgessApi('/me', 'get', null);
}

/**
 * Calls POST /api/workspace-addon/ask with the user's message and Workspace context.
 *
 * @param {string} message User's natural-language question or command.
 * @param {Object} context Extracted Gmail/Drive/Sheets context object.
 * @param {string=} sessionId Optional GUID session ID for multi-turn continuity.
 * @param {Array=} history Optional chat history turns [{role, content}].
 * @return {{ok: boolean, status: number, data: Object|null, error: string|null}}
 */
function askBurgessBuddy(message, context, sessionId, history) {
  var body = {
    message: message,
    context: context || null,
    history: history || []
  };
  if (sessionId) {
    body.sessionId = sessionId;
  }
  return callBurgessApi('/ask', 'post', body);
}
