#include <stdio.h>
#include <stdlib.h>

static int seen(int *arr, int n, int x) {
    for (int i = 0; i < n; i++) {
        if (arr[i] == x) return 1;
    }
    return 0;
}

int main(void) {
    int n;
    if (scanf("%d", &n) != 1 || n < 0) return 1;
    int *vals = malloc(sizeof(int) * (n > 0 ? n : 1));
    int *out = malloc(sizeof(int) * (n > 0 ? n : 1));
    if (!vals || !out) return 1;
    for (int i = 0; i < n; i++) {
        if (scanf("%d", &vals[i]) != 1) return 1;
    }
    int m = 0;
    for (int i = 0; i < n; i++) {
        if (!seen(out, m, vals[i])) out[m++] = vals[i];
    }
    for (int i = 0; i < m; i++) {
        if (i) putchar(' ');
        printf("%d", out[i]);
    }
    putchar('\n');
    free(vals);
    free(out);
    return 0;
}
