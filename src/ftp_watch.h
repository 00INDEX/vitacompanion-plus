#pragma once

/* Connects to the FTP server and reads the greeting. Returns the reply
 * code (for example 220) when the server answers, or a negative error. */
int ftp_watch_probe(const char *ip, unsigned short port);

/* Appends the reason and the FTP thread report to the watch log. */
void ftp_watch_log(const char *reason, int probe_result);
