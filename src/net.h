#pragma once

int net_start(void);
void net_end();
int net_thread(unsigned int args, void *argp);
void net_ftp_request_restart(void);
void net_ftp_status(char *buf, unsigned int size);
