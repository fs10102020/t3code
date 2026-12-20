function t3 --wraps=t3 --description 'T3 Code CLI (routes `t3 update` through t3-patches update: AUR + patches + connected harnesses)'
    if test (count $argv) -ge 1; and test "$argv[1]" = "update"
        set -l route_aur 1
        set -l show_help 0
        set -l forwarded
        set -l expect_val 0
        for arg in $argv[2..-1]
            if test $expect_val -eq 1
                set -a forwarded $arg
                set expect_val 0
                continue
            end
            switch $arg
                case -h --help
                    set show_help 1
                case -y --yes
                    # handled automatically by t3-patches update
                case --force --skip-tests --no-harnesses --no-wait --no-heal
                    set -a forwarded $arg
                case --backend --healer-chain --reviewer-chain
                    set -a forwarded $arg
                    set expect_val 1
                case '--backend=*' '--healer-chain=*' '--reviewer-chain=*'
                    set -a forwarded $arg
                case '*'
                    set route_aur 0
            end
        end
        if test $route_aur -eq 1; and command -sq t3-patches
            if test $show_help -eq 1
                t3-patches update --help
                set -l rc $status
                echo "(Use 'command t3 update --help' for standalone T3 CLI update options)"
                return $rc
            end
            echo "[t3] Updating T3 Code (AUR + local patches) and connected harnesses (use 'command t3 update' for standalone CLI)"
            t3-patches update $forwarded
            return $status
        end
    end
    command t3 $argv
end
