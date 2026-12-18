/**
 * Configuration helpers for the Burgess Buddy Google Workspace Add-on.
 *
 * Override the default API URL in Apps Script Project Settings -> Script Properties:
 *   BURGESS_API_BASE_URL = https://test-portal2backend.burgess-inc.com/BackEnd/api/workspace-addon
 */

var DEFAULT_API_BASE_URL = 'https://portal2backend.burgess-inc.com/BackEnd/api/workspace-addon';
var PORTAL_BASE_URL = 'https://portal2.burgess-inc.com';

/**
 * Returns the configured BurgessApi Workspace Add-on base URL (without trailing slash).
 * @return {string}
 */
function getApiBaseUrl() {
  var configured = PropertiesService.getScriptProperties().getProperty('BURGESS_API_BASE_URL');
  var base = (configured && configured.trim()) ? configured.trim() : DEFAULT_API_BASE_URL;
  return base.replace(/\/+$/, '');
}

/**
 * Returns the Burgess Portal frontend base URL (without trailing slash).
 * @return {string}
 */
function getPortalBaseUrl() {
  var configured = PropertiesService.getScriptProperties().getProperty('BURGESS_PORTAL_BASE_URL');
  var base = (configured && configured.trim()) ? configured.trim() : PORTAL_BASE_URL;
  return base.replace(/\/+$/, '');
}
