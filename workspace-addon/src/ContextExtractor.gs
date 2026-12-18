/**
 * Extracts normalized context payloads from Gmail, Google Drive, and Google Sheets
 * trigger events so BurgessApi receives clean metadata for every request.
 */

/**
 * Detects the current host app from an Add-on event object.
 * @param {Object} e Event object from Google Workspace Add-on trigger.
 * @return {string} 'gmail' | 'drive' | 'sheets' | 'workspace'
 */
function detectHostApp(e) {
  if (e && e.commonEventObject && e.commonEventObject.hostApp) {
    var host = String(e.commonEventObject.hostApp).toLowerCase();
    if (host === 'gmail' || host === 'drive' || host === 'sheets') {
      return host;
    }
  }
  if (e && e.gmail) return 'gmail';
  if (e && e.drive) return 'drive';
  if (e && e.sheets) return 'sheets';
  return 'workspace';
}

/**
 * Extracts active Gmail message metadata + snippet + attachment list.
 * Requires gmail.addons.current.message.readonly scope.
 *
 * @param {Object} e Gmail contextual trigger event object.
 * @return {Object} Normalized WorkspaceAddonContextDto payload.
 */
function extractGmailContext(e) {
  var ctx = {
    hostApp: 'gmail',
    emailMessageId: null,
    emailThreadId: null,
    emailSubject: null,
    emailFrom: null,
    emailTo: null,
    emailDate: null,
    emailSnippet: null,
    attachments: []
  };

  if (!e || !e.gmail || !e.gmail.messageId) {
    return ctx;
  }

  try {
    if (e.gmail.accessToken) {
      GmailApp.setCurrentMessageAccessToken(e.gmail.accessToken);
    }

    var message = GmailApp.getMessageById(e.gmail.messageId);
    if (!message) {
      return ctx;
    }

    ctx.emailMessageId = e.gmail.messageId;
    ctx.emailThreadId = e.gmail.threadId || message.getThread().getId();
    ctx.emailSubject = message.getSubject() || '(No Subject)';
    ctx.emailFrom = message.getFrom() || '';
    ctx.emailTo = message.getTo() || '';
    ctx.emailDate = message.getDate() ? message.getDate().toISOString() : null;

    var plainBody = message.getPlainBody() || '';
    ctx.emailSnippet = plainBody.trim().substring(0, 1500);

    var rawAttachments = message.getAttachments({ includeInlineImages: false }) || [];
    ctx.attachments = rawAttachments.map(function (att) {
      return {
        fileName: att.getName(),
        mimeType: att.getContentType(),
        sizeBytes: att.getSize()
      };
    });
  } catch (err) {
    console.warn('extractGmailContext warning: ' + err.message);
  }

  return ctx;
}

/**
 * Extracts metadata for the first selected item in Google Drive.
 *
 * @param {Object} e Drive onItemsSelectedTrigger event object.
 * @return {Object} Normalized WorkspaceAddonContextDto payload.
 */
function extractDriveContext(e) {
  var ctx = {
    hostApp: 'drive',
    driveItemId: null,
    driveItemName: null,
    driveItemMimeType: null,
    driveItemUrl: null
  };

  if (!e || !e.drive || !e.drive.selectedItems || e.drive.selectedItems.length === 0) {
    return ctx;
  }

  var item = e.drive.selectedItems[0];
  ctx.driveItemId = item.id || null;
  ctx.driveItemName = item.title || null;
  ctx.driveItemMimeType = item.mimeType || null;
  ctx.driveItemUrl = item.id ? ('https://drive.google.com/file/d/' + item.id + '/view') : null;

  return ctx;
}

/**
 * Extracts metadata for the active Google Sheet.
 *
 * @return {Object} Normalized WorkspaceAddonContextDto payload.
 */
function extractSheetsContext() {
  var ctx = {
    hostApp: 'sheets',
    spreadsheetId: null,
    spreadsheetName: null,
    activeSheetName: null
  };

  try {
    var ss = SpreadsheetApp.getActiveSpreadsheet();
    if (ss) {
      ctx.spreadsheetId = ss.getId();
      ctx.spreadsheetName = ss.getName();
      var activeSheet = ss.getActiveSheet();
      if (activeSheet) {
        ctx.activeSheetName = activeSheet.getName();
      }
    }
  } catch (err) {
    console.warn('extractSheetsContext warning: ' + err.message);
  }

  return ctx;
}
