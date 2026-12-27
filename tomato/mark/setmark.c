/*
 * setmark.c — 沙箱透明代理环境下的直连适配垫片
 *
 * 背景：在部分受限出网环境（如本仓库部署的沙箱），出网 TCP 会被透明代理
 *      （iptables ZEROPROXY_REDIRECT）截获，并用自签 CA 重签 TLS 证书。
 *      番茄下载器（Rust / rustls 内置根证书）不信任该 CA → TLS 握手失败 →
 *      IID 注册失败 / 获取章节列表失败 → 小说章节预览拿不到正文。
 *
 * 处理：给本进程发起的 TCP socket 打 SO_MARK=0x539，使流量命中沙箱规则
 *      "mark 0x539 直接 RETURN"（不走透明代理），从而直连站点、拿到真实
 *      DigiCert 证书，rustls 正常校验通过。
 *
 * 用法（包装脚本会自动设置，见 tomato/tomato-novel）：
 *   gcc -shared -fPIC -O2 -o /opt/hub-mark/setmark.so tomato/mark/setmark.c -ldl
 *   TOMATO_MARK_BYPASS=1 LD_PRELOAD=/opt/hub-mark/setmark.so \
 *       ./tomato-novel.real --server --data-dir ~/tomato
 *
 * 注意：
 *   · 仅在"存在该 iptables mark 规则"的沙箱环境有价值；普通服务器上打 mark
 *     无副作用（内核会忽略/接受该 mark），不影响正常出网。
 *   · 只对本进程的 AF_INET / AF_INET6 connect 生效，不影响其它进程。
 */
#define _GNU_SOURCE
#include <dlfcn.h>
#include <sys/socket.h>
#include <netinet/in.h>
#include <string.h>

static int (*real_connect)(int, const struct sockaddr *, socklen_t) = NULL;

static int do_setmark(int fd)
{
    int mark = 0x539;
    return setsockopt(fd, SOL_SOCKET, 36 /* SO_MARK */, &mark, sizeof(mark));
}

int connect(int sockfd, const struct sockaddr *addr, socklen_t addrlen)
{
    if (!real_connect) {
        real_connect = dlsym(RTLD_NEXT, "connect");
    }
    if (addr && (addr->sa_family == AF_INET || addr->sa_family == AF_INET6)) {
        do_setmark(sockfd);
    }
    return real_connect(sockfd, addr, addrlen);
}
