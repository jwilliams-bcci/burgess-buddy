/**
 * Google Workspace Add-on trigger entrypoints and action handlers.
 * Function names here must match src/appsscript.json.
 */

/**
 * Common homepage trigger (Gmail, Drive, and fallback).
 * @param {Object} e
 * @return {CardService.Card}
 */
function onHomepage(e) {
  var hostApp = detectHostApp(e);
  var context = { hostApp: hostApp };
  var meResult = fetchCurrentBuddyUser();

  var subtitleMap = {
    gmail: 'Gmail Assistant',
    drive: 'Google Drive Assistant',
    sheets: 'Google Sheets Assistant'
  };

  return buildMainShellCard(
    subtitleMap[hostApp] || 'Google Workspace Assistant',
    context,
    meResult
  );
}

/**
 * Gmail contextual trigger — fires when the user opens an email thread/message.
 * Phase 1: Extracts email metadata & attachments and wires the Ask Burgess Buddy box.
 * Phase 2 will add auto-classification for Inspection Intake and Report Request cards.
 *
 * @param {Object} e
 * @return {CardService.Card}
 */
function onGmailMessageOpen(e) {
  var context = extractGmailContext(e);
  var meResult = fetchCurrentBuddyUser();

  return buildMainShellCard(
    'Gmail — Email Context Active',
    context,
    meResult,
    'Ask about this email, address, builder, or inspection...'
  );
}

/**
 * Google Drive contextual trigger — fires when the user selects one or more files.
 * Phase 1: Displays selected file metadata and wires the Ask Burgess Buddy box.
 * Phase 3 will add one-click Attach to Inspection/Invoice and File to Builder Folder.
 *
 * @param {Object} e
 * @return {CardService.Card}
 */
function onDriveItemsSelected(e) {
  var context = extractDriveContext(e);
  var meResult = fetchCurrentBuddyUser();

  return buildMainShellCard(
    'Drive — File Selected',
    context,
    meResult,
    'e.g., ask about this file or reference an invoice #...'
  );
}

/**
 * Google Sheets homepage trigger.
 * Phase 1: Displays active workbook/tab metadata and wires the Ask Burgess Buddy box.
 * Phase 4 will add one-click "Insert into Sheet" for tabular Reporter results.
 *
 * @param {Object} e
 * @return {CardService.Card}
 */
function onSheetsHomepage(e) {
  var context = extractSheetsContext();
  var meResult = fetchCurrentBuddyUser();

  return buildMainShellCard(
    'Sheets — Reporting Assistant',
    context,
    meResult,
    'e.g., top defect categories last week on jurassic parkway for lennar'
  );
}

/**
 * Action handler for the "Ask Buddy" submit button.
 * @param {Object} e
 * @return {CardService.ActionResponse}
 */
function onAskBuddySubmit(e) {
  var formInputs = (e && e.formInput) ? e.formInput : {};
  var prompt = (formInputs.buddyPrompt || '').trim();

  if (!prompt) {
    return CardService.newActionResponseBuilder()
      .setNotification(CardService.newNotification().setText('Please enter a question or command first.'))
      .build();
  }

  var context = {};
  if (e && e.parameters && e.parameters.contextJson) {
    try {
      context = JSON.parse(e.parameters.contextJson);
    } catch (err) {
      context = {};
    }
  }

  var session = loadChatSession();
  var apiResult = askBurgessBuddy(prompt, context, session.sessionId, session.history);

  if (apiResult.ok && apiResult.data) {
    var updatedHistory = session.history.concat([
      { role: 'user', content: prompt },
      { role: 'assistant', content: apiResult.data.reply || '' }
    ]);
    saveChatSession(apiResult.data.sessionId || session.sessionId, updatedHistory);
  }

  var answerCard = buildAnswerCard(prompt, context, apiResult);
  return CardService.newActionResponseBuilder()
    .setNavigation(CardService.newNavigation().pushCard(answerCard))
    .build();
}

/**
 * Action handler to refresh the /me connection status card.
 * @param {Object} e
 * @return {CardService.ActionResponse}
 */
function onRefreshStatus(e) {
  var card = onHomepage(e);
  return CardService.newActionResponseBuilder()
    .setNavigation(CardService.newNavigation().updateCard(card))
    .setNotification(CardService.newNotification().setText('Connection status refreshed.'))
    .build();
}

/**
 * Action handler to reset the chat session history.
 * @param {Object} e
 * @return {CardService.ActionResponse}
 */
function onClearSession(e) {
  clearChatSession();
  var context = {};
  if (e && e.parameters && e.parameters.contextJson) {
    try {
      context = JSON.parse(e.parameters.contextJson);
    } catch (err) {
      context = {};
    }
  }
  var meResult = fetchCurrentBuddyUser();
  var card = buildMainShellCard('New Chat Started', context, meResult);

  return CardService.newActionResponseBuilder()
    .setNavigation(CardService.newNavigation().updateCard(card))
    .setNotification(CardService.newNotification().setText('Started a new chat session.'))
    .build();
}
