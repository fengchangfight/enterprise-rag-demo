<?php
// Read the LoginController.php
$file = '/var/www/html/custom_apps/user_oidc/lib/Controller/LoginController.php';
$content = file_get_contents($file);

// Find the redirect block in code() method (end of method)
$oldBlock = <<<'PHP'
		$this->logger->debug('Redirecting user');

		$redirectUrl = $this->session->get(self::REDIRECT_AFTER_LOGIN . $sessionKeySuffix);
		$this->cleanupSessionState($sessionKeySuffix);
		if ($redirectUrl) {
			return $this->getRedirectResponse($redirectUrl);
		}

		/** Replace with ServerVersion once we depends on NC 31 */
		$is32OrGreater = version_compare($this->config->getSystemValueString('version', '0.0.0'), '32.0.0', '>=');
		return new RedirectResponse($is32OrGreater ? $this->urlGenerator->linkToDefaultPageUrl() : \OC_Util::getDefaultPageUrl());
PHP;

$newBlock = <<<'PHP'
		$this->logger->debug('Redirecting user');

		$redirectUrl = $this->session->get(self::REDIRECT_AFTER_LOGIN . $sessionKeySuffix);
		$this->cleanupSessionState($sessionKeySuffix);

		// Build target URL
		if ($redirectUrl) {
			$filtered = preg_replace('/^https?:\/\/[^\/]+/', '', $redirectUrl) ?? '';
			$targetUrl = (preg_match('/^\/[^\/]/', $filtered)) ? $filtered : $this->urlGenerator->getBaseUrl();
		} else {
			$is32OrGreater = version_compare($this->config->getSystemValueString('version', '0.0.0'), '32.0.0', '>=');
			$targetUrl = $is32OrGreater ? $this->urlGenerator->linkToDefaultPageUrl() : \OC_Util::getDefaultPageUrl();
		}

		// Use meta refresh to ensure cookies are properly set before redirect (fixes SameSite cookie drop on 302)
		return new DataDisplayResponse('<meta http-equiv="refresh" content="0; url=' . $targetUrl . '" />');
PHP;

$content = str_replace($oldBlock, $newBlock, $content);

if (strpos($content, 'meta http-equiv="refresh"') !== false) {
    file_put_contents($file, $content);
    echo "OK: Patch applied successfully\n";
} else {
    echo "FAIL: Could not find target block\n";
    exit(1);
}
