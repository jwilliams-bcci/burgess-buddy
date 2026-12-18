/**
 * CardService UI builders for the Burgess Buddy Google Workspace Add-on.
 */

var SESSION_STORAGE_KEY = 'BUDDY_CHAT_SESSION_V1';

/**
 * Loads the current user's lightweight chat session from UserProperties.
 * @return {{sessionId: string|null, history: Array}}
 */
function loadChatSession() {
  var raw = PropertiesService.getUserProperties().getProperty(SESSION_STORAGE_KEY);
  if (!raw) {
    return { sessionId: null, history: [] };
  }
  try {
    var parsed = JSON.parse(raw);
    return {
      sessionId: parsed.sessionId || null,
      history: Array.isArray(parsed.history) ? parsed.history.slice(-6) : []
    };
  } catch (err) {
    return { sessionId: null, history: [] };
  }
}

/**
 * Saves the current user's chat session to UserProperties (last 6 turns).
 * @param {string|null} sessionId
 * @param {Array} history
 */
function saveChatSession(sessionId, history) {
  var trimmed = Array.isArray(history) ? history.slice(-6) : [];
  PropertiesService.getUserProperties().setProperty(
    SESSION_STORAGE_KEY,
    JSON.stringify({ sessionId: sessionId || null, history: trimmed })
  );
}

/**
 * Clears the stored chat session.
 */
function clearChatSession() {
  PropertiesService.getUserProperties().deleteProperty(SESSION_STORAGE_KEY);
}

/**
 * Escapes HTML special characters for CardService widgets that accept basic HTML.
 * @param {string} text
 * @return {string}
 */
function escapeHtml(text) {
  return String(text || '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;');
}

/**
 * Converts basic Markdown bold (**text**) and newlines into CardService-safe HTML.
 * @param {string} markdownText
 * @return {string}
 */
function formatReplyForCard(markdownText) {
  var safe = escapeHtml(markdownText || '');
  safe = safe.replace(/\*\*(.+?)\*\*/g, '<b>$1</b>');
  safe = safe.replace(/\n/g, '<br>');
  return safe;
}

/**
 * Builds the standard branded CardHeader.
 * @param {string} subtitle
 * @return {CardService.CardHeader}
 */
function buildBrandHeader(subtitle) {
  return CardService.newCardHeader()
    .setTitle('Burgess Buddy')
    .setSubtitle(subtitle || 'Google Workspace Assistant')
    .setImageStyle(CardService.ImageStyle.CIRCLE)
    .setImageUrl('https://portal2.burgess-inc.com/favicon.ico');
}

/**
 * Builds the connection & identity status section from GET /api/workspace-addon/me.
 * @param {{ok: boolean, status: number, data: Object|null, error: string|null}} meResult
 * @return {CardService.CardSection}
 */
function buildStatusSection(meResult) {
  var section = CardService.newCardSection().setHeader('Connection Status');

  if (meResult && meResult.ok && meResult.data) {
    var user = meResult.data;
    var skillNames = (user.skills || []).map(function (s) {
      return s.displayName || s.skillKey;
    });

    section.addWidget(
      CardService.newDecoratedText()
        .setTopLabel('Signed in as')
        .setText(user.userName + ' (' + user.email + ')')
        .setBottomLabel(skillNames.length > 0 ? 'Skills: ' + skillNames.join(', ') : 'Connected to Burgess Portal')
        .setWrapText(true)
    );
  } else {
    var errMsg = (meResult && meResult.error) ? meResult.error : 'Not connected to BurgessApi.';
    section.addWidget(
      CardService.newTextParagraph().setText(
        '<font color="#C53030"><b>Connection issue:</b></font> ' + escapeHtml(errMsg)
      )
    );
  }

  var refreshBtn = CardService.newTextButton()
    .setText('Refresh Status')
    .setOnClickAction(CardService.newAction().setFunctionName('onRefreshStatus'));

  var portalBtn = CardService.newTextButton()
    .setText('Open Portal')
    .setOpenLink(CardService.newOpenLink().setUrl(getPortalBaseUrl()));

  section.addWidget(
    CardService.newButtonSet()
      .addButton(refreshBtn)
      .addButton(portalBtn)
  );

  return section;
}

/**
 * Builds the active context summary section for Gmail, Drive, or Sheets.
 * @param {Object} context
 * @return {CardService.CardSection|null}
 */
function buildContextSection(context) {
  if (!context || !context.hostApp) {
    return null;
  }

  if (context.hostApp === 'gmail' && context.emailMessageId) {
    var section = CardService.newCardSection().setHeader('Current Email Context');
    section.addWidget(
      CardService.newDecoratedText()
        .setTopLabel('Subject')
        .setText(context.emailSubject || '(No Subject)')
        .setBottomLabel('From: ' + (context.emailFrom || 'Unknown'))
        .setWrapText(true)
    );

    if (context.attachments && context.attachments.length > 0) {
      var attNames = context.attachments.map(function (a) { return a.fileName; }).join(', ');
      section.addWidget(
        CardService.newDecoratedText()
          .setTopLabel('Attachments (' + context.attachments.length + ')')
          .setText(attNames)
          .setWrapText(true)
      );
    }
    return section;
  }

  if (context.hostApp === 'drive' && context.driveItemId) {
    var driveSection = CardService.newCardSection().setHeader('Selected Drive File');
    driveSection.addWidget(
      CardService.newDecoratedText()
        .setTopLabel('File')
        .setText(context.driveItemName || context.driveItemId)
        .setBottomLabel(context.driveItemMimeType || '')
        .setWrapText(true)
    );
    return driveSection;
  }

  if (context.hostApp === 'sheets' && context.spreadsheetId) {
    var sheetsSection = CardService.newCardSection().setHeader('Active Spreadsheet');
    sheetsSection.addWidget(
      CardService.newDecoratedText()
        .setTopLabel('Workbook')
        .setText(context.spreadsheetName || 'Untitled Spreadsheet')
        .setBottomLabel('Tab: ' + (context.activeSheetName || 'Sheet1'))
        .setWrapText(true)
    );
    return sheetsSection;
  }

  return null;
}

/**
 * Builds the persistent "Ask Burgess Buddy" prompt section at the bottom of the sidebar.
 * @param {Object} context
 * @param {string=} hint
 * @return {CardService.CardSection}
 */
function buildAskBuddySection(context, hint) {
  var section = CardService.newCardSection().setHeader('Ask Burgess Buddy');

  var placeholder = hint || 'e.g., top defect categories last week on jurassic parkway for lennar';
  var input = CardService.newTextInput()
    .setFieldName('buddyPrompt')
    .setTitle('Ask a question or give a command')
    .setHint(placeholder)
    .setMultiline(true);

  section.addWidget(input);

  var askAction = CardService.newAction()
    .setFunctionName('onAskBuddySubmit')
    .setParameters({
      contextJson: JSON.stringify(context || {})
    });

  var askBtn = CardService.newTextButton()
    .setText('Ask Buddy')
    .setTextButtonStyle(CardService.TextButtonStyle.FILLED)
    .setOnClickAction(askAction);

  var clearAction = CardService.newAction()
    .setFunctionName('onClearSession')
    .setParameters({
      contextJson: JSON.stringify(context || {})
    });

  var clearBtn = CardService.newTextButton()
    .setText('New Chat')
    .setOnClickAction(clearAction);

  section.addWidget(
    CardService.newButtonSet()
      .addButton(askBtn)
      .addButton(clearBtn)
  );

  return section;
}

/**
 * Builds the main shell card for Gmail, Drive, or Sheets.
 * @param {string} subtitle
 * @param {Object} context
 * @param {Object=} meResult
 * @param {string=} promptHint
 * @return {CardService.Card}
 */
function buildMainShellCard(subtitle, context, meResult, promptHint) {
  var builder = CardService.newCardBuilder()
    .setHeader(buildBrandHeader(subtitle));

  var contextSection = buildContextSection(context);
  if (contextSection) {
    builder.addSection(contextSection);
  }

  if (meResult) {
    builder.addSection(buildStatusSection(meResult));
  }

  builder.addSection(buildAskBuddySection(context, promptHint));

  return builder.build();
}

/**
 * Builds a response card displaying Burgess Buddy's answer, optional data preview,
 * optional contract sources, and a follow-up Ask Buddy box.
 *
 * @param {string} userPrompt
 * @param {Object} context
 * @param {{ok: boolean, status: number, data: Object|null, error: string|null}} apiResult
 * @return {CardService.Card}
 */
function buildAnswerCard(userPrompt, context, apiResult) {
  var builder = CardService.newCardBuilder()
    .setHeader(buildBrandHeader('Burgess Buddy Reply'));

  var promptSection = CardService.newCardSection();
  promptSection.addWidget(
    CardService.newDecoratedText()
      .setTopLabel('You asked')
      .setText(userPrompt)
      .setWrapText(true)
  );
  builder.addSection(promptSection);

  var answerSection = CardService.newCardSection().setHeader('Answer');

  if (!apiResult || !apiResult.ok || !apiResult.data) {
    var errorText = (apiResult && apiResult.error) ? apiResult.error : 'Unexpected error calling Burgess Buddy.';
    answerSection.addWidget(
      CardService.newTextParagraph().setText(
        '<font color="#C53030"><b>Error:</b></font> ' + escapeHtml(errorText)
      )
    );
  } else {
    var data = apiResult.data;
    answerSection.addWidget(
      CardService.newTextParagraph().setText(formatReplyForCard(data.reply || 'No response returned.'))
    );

    // Compact table preview if Reporter returned rows
    if (Array.isArray(data.columns) && data.columns.length > 0 && Array.isArray(data.rows) && data.rows.length > 0) {
      var previewLimit = Math.min(data.rows.length, 5);
      var lines = [];
      for (var i = 0; i < previewLimit; i++) {
        var row = data.rows[i];
        var parts = data.columns.slice(0, 4).map(function (col) {
          var val = row[col];
          return '<b>' + escapeHtml(col) + ':</b> ' + escapeHtml(val === null || val === undefined ? '' : String(val));
        });
        lines.push('• ' + parts.join(' | '));
      }
      if (data.totalRows > previewLimit) {
        lines.push('<i>Showing ' + previewLimit + ' of ' + data.totalRows + ' rows.</i>');
      }
      answerSection.addWidget(CardService.newTextParagraph().setText(lines.join('<br>')));
    }

    // Contract citations if ContractReader returned sources
    if (Array.isArray(data.sources) && data.sources.length > 0) {
      var srcSection = CardService.newCardSection().setHeader('Sources');
      data.sources.slice(0, 5).forEach(function (src) {
        var widget = CardService.newDecoratedText()
          .setTopLabel(src.scopeType || 'Document')
          .setText(src.fileName || 'Contract File')
          .setBottomLabel(src.docDate || '')
          .setWrapText(true);
        if (src.webViewLink) {
          widget.setOpenLink(CardService.newOpenLink().setUrl(src.webViewLink));
        }
        srcSection.addWidget(widget);
      });
      builder.addSection(srcSection);
    }
  }

  builder.addSection(answerSection);
  builder.addSection(buildAskBuddySection(context, 'Ask a follow-up question...'));

  return builder.build();
}
