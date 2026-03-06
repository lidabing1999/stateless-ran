#!/bin/bash
# =============================================================================
# Stateless RAN — 端到端会话仿真部署脚本
# =============================================================================
# 镜像管理（首次或代码改动后执行，镜像保留在 minikube 不受 clean 影响）：
#   ./deploy.sh build                  # 构建全部镜像（无状态UP/有状态UP/CP/UE）
#
# 部署（clean 后直接运行，无需重新 build）：
#   ./deploy.sh deploy-stateless       # 部署无状态 UP 实验环境
#   ./deploy.sh deploy-stateful        # 部署有状态 UP 对比实验环境
#
# 实验操作：
#   ./deploy.sh crash-stateless        # 软性宕机无状态 UP（Deployment 自动重建）
#   ./deploy.sh crash-hard-stateless   # 硬性停止无状态 UP（scale=0）
#   ./deploy.sh crash-stateful         # 软性宕机有状态 UP（触发 CP 信令延迟）
#   ./deploy.sh crash-hard-stateful    # 硬性停止有状态 UP（scale=0）
#   ./deploy.sh collect                # 采集 CSV 指标到 ./collected/时间戳/
#   ./deploy.sh logs                   # 查看所有组件日志
#
# 清理（镜像保留，清理后可直接 deploy）：
#   ./deploy.sh clean-stateless        # 清理无状态 UP 实验环境
#   ./deploy.sh clean-stateful         # 清理有状态 UP 实验环境
# =============================================================================

set -e
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"

# --- 颜色输出 ---
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
CYAN='\033[0;36m'
NC='\033[0m'

log()  { echo -e "${GREEN}[Deploy]${NC} $1"; }
warn() { echo -e "${YELLOW}[Warn]${NC} $1"; }
err()  { echo -e "${RED}[Error]${NC} $1"; }
head() { echo -e "\n${CYAN}========== $1 ==========${NC}"; }

# --- 构建所有镜像（无状态UP + 有状态UP + CP + UE）---
build() {
    head "构建所有 Docker 镜像"

    log "[1/4] 构建无状态 UP Simulator v2.0..."
    docker build -t ran-up-simulator:v2.0 -f "$SCRIPT_DIR/Dockerfile" "$SCRIPT_DIR"
    minikube image load ran-up-simulator:v2.0

    log "[2/4] 构建有状态 UP Simulator v1.0..."
    docker build -t ran-up-stateful:v1.0 -f "$SCRIPT_DIR/Dockerfile.stateful" "$SCRIPT_DIR"
    minikube image load ran-up-stateful:v1.0

    log "[3/4] 构建 CP Simulator v1.0..."
    docker build -t ran-cp-simulator:v1.0 -f "$SCRIPT_DIR/Dockerfile.cp" "$SCRIPT_DIR"
    minikube image load ran-cp-simulator:v1.0

    log "[4/4] 构建 UE Simulator v1.0..."
    docker build -t ran-ue-simulator:v1.0 -f "$SCRIPT_DIR/Dockerfile.ue" "$SCRIPT_DIR"
    minikube image load ran-ue-simulator:v1.0

    log "所有镜像构建并加载完成 ✓"
    minikube image ls | grep -E "ran-(up|cp|ue)-simulator|ran-up-stateful"
}

# --- 公共基础设施（CockroachDB + Redis + CP）---
deploy_infra() {
    log "1/3 部署 CockroachDB (Tier 2)..."
    kubectl apply -f "$SCRIPT_DIR/cockroachdb.yaml"
    log "等待 CockroachDB 就绪..."
    kubectl wait --for=condition=available deployment/cockroachdb --timeout=120s 2>/dev/null || \
        warn "CockroachDB 可能需要更多时间启动"

    log "2/3 部署 Redis DaemonSet (Tier 1)..."
    kubectl apply -f "$SCRIPT_DIR/redis-tier1.yaml"
    sleep 2

    log "3/3 部署 CP Simulator (控制面) — UP_SERVICE_HOST=${1:-up-service}..."
    # 如果需要覆盖 UP_SERVICE_HOST（有状态实验），用 sed 替换后 apply
    if [ "${1:-up-service}" != "up-service" ]; then
        kubectl delete pod ran-cp-instance --ignore-not-found 2>/dev/null || true
        sleep 1
        sed "s/value: \"up-service\"/value: \"${1}\"/" "$SCRIPT_DIR/cp-pod.yaml" | kubectl apply -f -
    else
        kubectl apply -f "$SCRIPT_DIR/cp-pod.yaml"
    fi
    log "等待 CP 就绪..."
    kubectl wait --for=condition=Ready pod/ran-cp-instance --timeout=60s 2>/dev/null || \
        warn "CP Pod 可能需要更多时间启动"
}

# --- 部署无状态 UP 实验环境 ---
deploy_stateless() {
    head "部署无状态 UP 实验环境"
    deploy_infra "up-service"

    log "部署无状态 UP Service + Deployment..."
    kubectl apply -f "$SCRIPT_DIR/up-service.yaml"
    kubectl apply -f "$SCRIPT_DIR/up-deployment.yaml"
    log "等待无状态 UP 就绪..."
    kubectl wait --for=condition=available deployment/ran-up --timeout=60s 2>/dev/null || \
        warn "UP Deployment 可能需要更多时间启动"

    log "部署 UE Simulator..."
    kubectl delete pod ran-ue-instance --ignore-not-found 2>/dev/null || true
    kubectl apply -f "$SCRIPT_DIR/ue-pod.yaml"

    head "无状态实验部署完成"
    kubectl get pods -o wide
    echo ""
    kubectl get svc
}

# --- 部署有状态 UP 对比实验环境 ---
deploy_stateful() {
    head "部署有状态 UP 对比实验环境"
    # CP 告知 UE 去连 up-stateful-service
    deploy_infra "up-stateful-service"

    log "部署有状态 UP Deployment + Service..."
    kubectl apply -f "$SCRIPT_DIR/up-stateful-deployment.yaml"
    log "等待有状态 UP 就绪..."
    kubectl wait --for=condition=available deployment/ran-up-stateful --timeout=60s 2>/dev/null || \
        warn "有状态 UP Deployment 可能需要更多时间启动"

    log "部署 UE Simulator..."
    kubectl delete pod ran-ue-instance --ignore-not-found 2>/dev/null || true
    kubectl apply -f "$SCRIPT_DIR/ue-pod.yaml"

    head "有状态对比实验部署完成"
    kubectl get pods -o wide
    echo ""
    kubectl get svc
}

# --- 软性宕机无状态 UP ---
crash_stateless() {
    head "软性宕机无状态 UP — 自愈演示"
    echo ""
    log "当前无状态 UP Pod："
    kubectl get pods -l app=ran-up -o wide
    echo ""

    warn "⚠  即将强制删除无状态 UP Pod，模拟突发宕机..."
    warn "   预期行为："
    warn "   1. Deployment Controller 自动重建新 UP Pod"
    warn "   2. 新 UP 通过 Read-Through 从 CockroachDB 恢复上下文（几十~百毫秒）"
    warn "   3. UE 端仅短暂卡顿，Loss 迅速恢复至 0%，会话不中断"
    warn "   4. CP 全程无任何重建信令（零信令）"
    echo ""

    read -p "按 Enter 执行宕机... " _
    kubectl delete pod -l app=ran-up --grace-period=0 --force 2>/dev/null || \
        kubectl delete pod -l app=ran-up
    echo ""
    log "无状态 UP Pod 已销毁！正在观察恢复..."

    for i in $(seq 1 30); do
        status=$(kubectl get pods -l app=ran-up --no-headers 2>/dev/null | awk '{print $3}')
        name=$(kubectl get pods -l app=ran-up --no-headers 2>/dev/null | awk '{print $1}')
        log "[$i] Pod: $name, Status: $status"
        if [ "$status" = "Running" ]; then
            echo ""
            log "✓ 新无状态 UP Pod 已就绪，查看恢复日志："
            sleep 2
            kubectl logs "$name" --tail=20
            break
        fi
        sleep 1
    done

    echo ""
    log "持续观察: kubectl logs -l app=ran-up -f"
    log "验证 Loss:  kubectl logs ran-ue-instance -f"
    log "验证零信令: kubectl logs ran-cp-instance"
}

# --- 查看日志 ---
show_logs() {
    head "组件日志"
    echo ""
    log "--- CP Simulator ---"
    kubectl logs ran-cp-instance --tail=10 2>/dev/null || warn "CP Pod 不存在"
    echo ""
    log "--- UP Simulator (无状态) ---"
    kubectl logs -l app=ran-up --tail=15 2>/dev/null || warn "无状态 UP Pod 不存在"
    echo ""
    sf_pod=$(kubectl get pods -l app=ran-up-stateful --no-headers 2>/dev/null | awk '{print $1}' | head -1)
    if [ -n "$sf_pod" ]; then
        log "--- UP Simulator (有状态) ---"
        kubectl logs -l app=ran-up-stateful --tail=15 2>/dev/null
        echo ""
    fi
    log "--- UE Simulator ---"
    kubectl logs ran-ue-instance --tail=15 2>/dev/null || warn "UE Pod 不存在"
}

# --- 清理无状态 UP 实验环境 ---
clean_stateless() {
    head "清理无状态 UP 实验环境（镜像保留）"
    kubectl delete -f "$SCRIPT_DIR/ue-pod.yaml" --ignore-not-found
    kubectl delete -f "$SCRIPT_DIR/up-deployment.yaml" --ignore-not-found
    kubectl delete -f "$SCRIPT_DIR/up-service.yaml" --ignore-not-found
    kubectl delete -f "$SCRIPT_DIR/cp-pod.yaml" --ignore-not-found
    kubectl delete -f "$SCRIPT_DIR/redis-tier1.yaml" --ignore-not-found
    kubectl delete -f "$SCRIPT_DIR/cockroachdb.yaml" --ignore-not-found
    log "无状态实验环境已清理 ✓  → 可直接运行: ./deploy.sh deploy-stateless"
}

# --- 清理有状态 UP 实验环境 ---
clean_stateful() {
    head "清理有状态 UP 实验环境（镜像保留）"
    kubectl delete -f "$SCRIPT_DIR/ue-pod.yaml" --ignore-not-found
    kubectl delete -f "$SCRIPT_DIR/up-stateful-deployment.yaml" --ignore-not-found
    kubectl delete -f "$SCRIPT_DIR/cp-pod.yaml" --ignore-not-found
    kubectl delete -f "$SCRIPT_DIR/redis-tier1.yaml" --ignore-not-found
    kubectl delete -f "$SCRIPT_DIR/cockroachdb.yaml" --ignore-not-found
    log "有状态实验环境已清理 ✓  → 可直接运行: ./deploy.sh deploy-stateful"
}

# --- 硬性停止无状态 UP（scale=0）---
crash_hard_stateless() {
    head "硬性停止无状态 UP — 永久宕机验证"
    warn "将无状态 UP Deployment 副本数设为 0（不会自动重建）"
    warn "用途：验证 UE 端在 UP 永久宕机时持续 GAP_ACTIVE=True 的行为"
    echo ""
    kubectl scale deployment ran-up --replicas=0
    log "无状态 UP 已完全停止："
    kubectl get pods -l app=ran-up
    echo ""
    log "恢复命令: kubectl scale deployment ran-up --replicas=1"
    log "观察 UE:  kubectl logs ran-ue-instance -f"
}

# --- 软性宕机有状态 UP ---
crash_stateful() {
    head "软性宕机有状态 UP — 对比实验"
    echo ""
    log "当前有状态 UP Pod："
    kubectl get pods -l app=ran-up-stateful -o wide 2>/dev/null || warn "有状态 UP 未运行，请先执行: ./deploy.sh deploy-stateful"
    echo ""

    warn "⚠  即将强制删除有状态 UP Pod，模拟突发宕机..."
    warn "   预期行为："
    warn "   1. Deployment Controller 自动重建新 UP Pod"
    warn "   2. 新 UP 需向 CP 发起信令重建上下文（约 2s 延迟）"
    warn "   3. 恢复期间所有数据包被丢弃，Loss 持续 100%"
    warn "   4. 每次宕机产生 N 条 CP 信令（signaling storm）"
    echo ""

    read -p "按 Enter 执行宕机... " _
    kubectl delete pod -l app=ran-up-stateful --grace-period=0 --force 2>/dev/null || \
        kubectl delete pod -l app=ran-up-stateful
    echo ""
    log "有状态 UP Pod 已销毁！正在观察恢复..."

    for i in $(seq 1 30); do
        status=$(kubectl get pods -l app=ran-up-stateful --no-headers 2>/dev/null | awk '{print $3}')
        name=$(kubectl get pods -l app=ran-up-stateful --no-headers 2>/dev/null | awk '{print $1}')
        log "[$i] Pod: $name, Status: $status"
        if [ "$status" = "Running" ]; then
            echo ""
            log "✓ 新有状态 UP Pod 已就绪，查看恢复日志（注意 CP 信令次数）："
            sleep 3
            kubectl logs "$name" --tail=20
            break
        fi
        sleep 1
    done

    echo ""
    log "持续观察: kubectl logs -l app=ran-up-stateful -f"
    log "验证 Loss:  kubectl logs ran-ue-instance -f"
    log "统计信令:   kubectl logs ran-cp-instance"
}

# --- 硬性停止有状态 UP（scale=0）---
crash_hard_stateful() {
    head "硬性停止有状态 UP — 永久宕机验证"
    warn "将有状态 UP Deployment 副本数设为 0（不会自动重建）"
    warn "用途：对比无状态场景验证有状态 UP 永久宕机后 UE 无法恢复"
    echo ""
    kubectl scale deployment ran-up-stateful --replicas=0
    log "有状态 UP 已完全停止："
    kubectl get pods -l app=ran-up-stateful
    echo ""
    log "恢复命令: kubectl scale deployment ran-up-stateful --replicas=1"
    log "观察 UE:  kubectl logs ran-ue-instance -f"
}

# --- 采集实验数据 CSV ---
collect() {
    head "采集实验指标 CSV"
    COLLECT_DIR="$SCRIPT_DIR/collected/$(date +%Y%m%d_%H%M%S)"
    mkdir -p "$COLLECT_DIR"
    log "保存到: $COLLECT_DIR"

    # 采集 UE 指标
    UE_POD="ran-ue-instance"
    if kubectl get pod "$UE_POD" &>/dev/null; then
        log "采集 UE 指标..."
        kubectl cp "${UE_POD}:/tmp/ue_metrics.csv" "$COLLECT_DIR/ue_metrics.csv" 2>/dev/null && \
            log "✓ ue_metrics.csv" || warn "UE 指标文件不存在（Pod 可能未写入）"
    else
        warn "UE Pod $UE_POD 不存在，跳过"
    fi

    # 采集无状态 UP 指标
    UP_POD=$(kubectl get pods -l app=ran-up --no-headers 2>/dev/null | awk '{print $1}' | head -1)
    if [ -n "$UP_POD" ]; then
        log "采集无状态 UP 指标（Pod: $UP_POD）..."
        kubectl cp "${UP_POD}:/tmp/up_metrics.csv" "$COLLECT_DIR/up_metrics_stateless.csv" 2>/dev/null && \
            log "✓ up_metrics_stateless.csv" || warn "UP 指标文件不存在"
    else
        warn "无状态 UP Pod 不存在，跳过"
    fi

    # 采集有状态 UP 指标
    SF_POD=$(kubectl get pods -l app=ran-up-stateful --no-headers 2>/dev/null | awk '{print $1}' | head -1)
    if [ -n "$SF_POD" ]; then
        log "采集有状态 UP 指标（Pod: $SF_POD）..."
        kubectl cp "${SF_POD}:/tmp/up_metrics.csv" "$COLLECT_DIR/up_metrics_stateful.csv" 2>/dev/null && \
            log "✓ up_metrics_stateful.csv" || warn "有状态 UP 指标文件不存在"
    else
        warn "有状态 UP Pod 不存在，跳过"
    fi

    echo ""
    log "已采集文件："
    ls -lh "$COLLECT_DIR"/ 2>/dev/null || warn "无文件采集到"
    echo ""
    log "生成实验图表："
    log "  python3 plot.py --all-dir $COLLECT_DIR --output-dir $COLLECT_DIR/figures"
}

# --- 主入口 ---
case "${1:-help}" in
    build)
        build
        ;;
    deploy-stateless)
        deploy_stateless
        ;;
    deploy-stateful)
        deploy_stateful
        ;;
    crash-stateless)
        crash_stateless
        ;;
    crash-hard-stateless)
        crash_hard_stateless
        ;;
    crash-stateful)
        crash_stateful
        ;;
    crash-hard-stateful)
        crash_hard_stateful
        ;;
    collect)
        collect
        ;;
    logs)
        show_logs
        ;;
    clean-stateless)
        clean_stateless
        ;;
    clean-stateful)
        clean_stateful
        ;;
    *)
        echo "用法: $0 <命令>"
        echo ""
        echo "镜像构建（首次或代码改动后执行，镜像不受 clean 影响）："
        echo "  build                  构建全部镜像（无状态UP + 有状态UP + CP + UE）"
        echo ""
        echo "部署（clean 后直接运行，不需要 build）："
        echo "  deploy-stateless       部署无状态 UP 实验环境（CockroachDB+Redis+CP+无状态UP+UE）"
        echo "  deploy-stateful        部署有状态 UP 对比实验环境（CockroachDB+Redis+CP+有状态UP+UE）"
        echo ""
        echo "实验操作："
        echo "  crash-stateless        软性宕机无状态 UP（Deployment 自动重建，演示自愈）"
        echo "  crash-hard-stateless   硬性停止无状态 UP（scale=0，不自动恢复）"
        echo "  crash-stateful         软性宕机有状态 UP（触发 CP 信令延迟，对比实验）"
        echo "  crash-hard-stateful    硬性停止有状态 UP（scale=0，不自动恢复）"
        echo ""
        echo "数据与日志："
        echo "  collect                从 Pod 采集 CSV 指标到 ./collected/时间戳/"
        echo "  logs                   查看所有组件日志"
        echo ""
        echo "清理（镜像保留，清理后可直接 deploy）："
        echo "  clean-stateless        清理无状态 UP 实验环境"
        echo "  clean-stateful         清理有状态 UP 实验环境"
        echo ""
        echo "典型实验流程："
        echo "  # 首次准备（只需一次）"
        echo "  ./deploy.sh build"
        echo ""
        echo "  # 实验 A：无状态 UP 自愈"
        echo "  ./deploy.sh deploy-stateless"
        echo "  # 等待 30s 稳定运行..."
        echo "  ./deploy.sh crash-stateless        # 软性宕机，演示自愈"
        echo "  # 等待 60s 采集恢复过程..."
        echo "  ./deploy.sh collect"
        echo "  ./deploy.sh clean-stateless"
        echo ""
        echo "  # 实验 B：有状态 UP 对比"
        echo "  ./deploy.sh deploy-stateful"
        echo "  ./deploy.sh crash-stateful         # 触发 CP 信令延迟"
        echo "  ./deploy.sh collect"
        echo "  ./deploy.sh clean-stateful"
        echo ""
        echo "  # 生成对比图表"
        echo "  python3 plot.py --all-dir ./collected/最新目录/"
        ;;
esac
