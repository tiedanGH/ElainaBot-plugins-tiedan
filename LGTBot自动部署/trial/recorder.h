// 试跑驱动用的记录器和对局替身: 把机器人会发出的每条消息、每张图记下来, 由 app/trial.py 整理。
//
// 输出目录 (一种跑法一个):
//   events.tsv  给程序看的, 一行一件事: 种类和几个字段, 制表符分隔, 写法见各处的 Event()
//   log.txt     按顺序的对局记录, 只留前面一段; 「一局的文字记录」从这里挑
//   said.txt    消息和图里出现过的文字, 去重, 查词用
//   html/       存下来的图 <编号>.html: 出现过新元素的, 加上每类最先两张和头两局的最后一张
#pragma once

#include <cctype>
#include <cstdint>
#include <filesystem>
#include <fstream>
#include <map>
#include <memory>
#include <optional>
#include <sstream>
#include <stdexcept>
#include <string>
#include <string_view>
#include <unordered_map>
#include <unordered_set>
#include <vector>

#include <unistd.h>

#include "bot_core/match_base.h"
#include "bot_core/msg_sender.h"
#include "utility/utils.h"

namespace trial {

inline std::string StripDigits(const std::string_view s)
{
    std::string out;
    out.reserve(s.size());
    for (const char c : s) {
        if (c < '0' || c > '9') {
            out += c;
        }
    }
    return out;
}

inline std::string Trim(const std::string_view s)
{
    const auto b = s.find_first_not_of(" \t\r\n");
    return b == std::string_view::npos ? std::string{} : std::string(s.substr(b, s.find_last_not_of(" \t\r\n") - b + 1));
}

class Recorder
{
  public:
    static Recorder& Get()
    {
        static Recorder r;
        return r;
    }

    void Open(const std::filesystem::path& dir, std::string avatar_dir)
    {
        dir_ = dir;
        avatar_dir_ = std::move(avatar_dir);
        std::filesystem::create_directories(dir_ / "html");
        events_.open(dir_ / "events.tsv", std::ios::binary);
        log_.open(dir_ / "log.txt", std::ios::binary);
        said_.open(dir_ / "said.txt", std::ios::binary);
    }

    const std::string& AvatarDir() const { return avatar_dir_; }

    // 写完马上落盘: 进程随时可能因为超时、崩溃没了
    void Event(const std::vector<std::string>& fields)
    {
        for (size_t i = 0; i < fields.size(); ++i) {
            events_ << (i ? "\t" : "") << OneLine_(fields[i]);
        }
        events_ << std::endl;
    }

    void Line(const std::string& line)
    {
        if (log_bytes_ < k_max_log) {
            log_bytes_ += line.size() + 1;
            log_ << line << std::endl;
        }
    }

    // 之后的消息都算这条指令引出来的。by_user: 真人的动作, 另外统计它一次引出多少条群消息
    void Command(std::string cmd, const bool by_user = false)
    {
        since_command_ = 0;
        command_ = std::move(cmd);
        if (by_user) {
            CloseBurst_();
            user_command_ = command_;
        }
    }
    const std::string& LastCommand() const { return command_; }

    // 现在在试哪个预设、哪个选项, 写进图的说明
    void Scene(std::string scene) { scene_ = std::move(scene); }

    // 这些字一旦被发出来就记成回显
    void Watch(std::vector<std::string> words) { watch_ = std::move(words); }

    // 最近的消息和图里出现过的短码, 随机玩家拿来当参数, 比瞎猜容易猜中牌的编号
    const std::vector<std::string>& Tokens() const { return tokens_; }

    uint64_t messages() const { return messages_; }

    void Message(const std::string& who, const std::string& text)
    {
        ++messages_;
        burst_ += who == "群" || who == "回群";
        CheckEcho_(who, text);
        CollectTokens_(text);
        if (++since_command_ > k_max_per_command) {
            Event({"problem", "loop", "已连续发送 " + std::to_string(k_max_per_command) + " 条消息且仍未停止", command_});
            Finish();
            _exit(6);
        }
        std::string indented;
        std::istringstream lines(text);
        for (std::string line; std::getline(lines, line);) {
            indented += (indented.empty() ? "" : "\n    ") + line;
            Said_(line);
        }
        Line("[" + who + "] " + indented);
    }

    // 记下一张图, 返回写在文字记录里的说法
    std::string Html(const std::string& who, const std::string& content, const uint32_t width)
    {
        ++images_;
        CheckEcho_(who, content);
        bool novel = false;
        std::string title;
        for (size_t i = 0; i < content.size();) {
            const bool is_tag = content[i] == '<' && i + 1 < content.size() &&
                (std::isalpha(static_cast<unsigned char>(content[i + 1])) || content[i + 1] == '/' || content[i + 1] == '!');
            size_t end = is_tag ? content.find('>', i) : content.find('<', i + 1);
            end = end == std::string::npos ? content.size() : end + is_tag;
            const std::string part = is_tag ? content.substr(i, end - i) : Trim(std::string_view(content).substr(i, end - i));
            if (!part.empty()) {
                novel |= elements_.insert(StripDigits(part)).second;
            }
            if (is_tag) {
                novel |= NewRefs_(part);
            } else if (!part.empty()) {
                CollectTokens_(part);
                Said_(part);
                if (title.empty() && part.find('{') == std::string::npos) {
                    title = OneLine_(part.substr(0, part.find('\n')));
                }
            }
            i = end;
        }
        const Image_ image{++image_no_, who, scene_, content, width};
        if (novel || kinds_[who]++ < k_first_of_kind) {
            Save_(image);
        }
        last_[who] = image;
        return "【图】" + title;
    }

    // 一局结束。头几局的最后一张图一定存
    void MatchOver(const bool finished)
    {
        Event({"match", finished ? "1" : "0"});
        for (const auto& [who, image] : last_) {
            if (matches_ < k_first_of_kind) {
                Save_(image);
            }
        }
        last_.clear();
        ++matches_;
    }

    void Finish()
    {
        CloseBurst_();
        Event({"total", std::to_string(messages_), std::to_string(images_), std::to_string(max_burst_), max_burst_command_});
    }

  private:
    struct Image_
    {
        uint64_t no_{0};
        std::string who_, scene_, content_;
        uint32_t width_{0};
    };

    static constexpr uint64_t k_max_log = 400 << 10;
    static constexpr uint64_t k_max_html = 4 << 20;
    static constexpr uint32_t k_max_per_command = 4000; // 一条指令引出这么多消息就当成死循环
    static constexpr uint32_t k_first_of_kind = 2;

    static std::string OneLine_(std::string s)
    {
        for (char& c : s) {
            c = c == '\n' || c == '\t' || c == '\r' ? ' ' : c;
        }
        return s;
    }

    // 标签里引用的图片。只差数字的也算不同的 (card_1.png、card_2.png)
    bool NewRefs_(const std::string_view tag)
    {
        bool novel = false;
        for (const std::string_view key : {"src=", "url("}) {
            for (size_t p = tag.find(key); p != std::string_view::npos; p = tag.find(key, p + 1)) {
                const size_t b = tag.find_first_not_of("\"'\\", p + key.size());
                const size_t e = b == std::string_view::npos ? b : tag.find_first_of("\"')>", b);
                if (e != std::string_view::npos && e - b < 400) { // 更长的是内嵌的图
                    novel |= elements_.emplace(tag.substr(b, e - b)).second;
                }
            }
        }
        return novel;
    }

    void CloseBurst_()
    {
        if (burst_ > max_burst_) {
            max_burst_ = burst_;
            max_burst_command_ = user_command_;
        }
        burst_ = 0;
    }

    void Said_(const std::string& text)
    {
        // 只有数字不同的留几十条: 「21点」这种要连着数字看, 不能只留第一条
        if (!text.empty() && text.size() < 4000 && ++similar_[StripDigits(text)] <= 40 && said_seen_.insert(text).second) {
            said_ << OneLine_(text) << '\n';
            said_.flush();
        }
    }

    void CollectTokens_(const std::string& text)
    {
        if (text.size() > 4000) {
            return;
        }
        std::string cur;
        for (size_t i = 0; i <= text.size(); ++i) {
            const unsigned char c = i < text.size() ? text[i] : ' ';
            if (c < 0x80 && std::isalnum(c)) {
                cur += static_cast<char>(c);
                continue;
            }
            if (!cur.empty() && cur.size() <= 6) {
                if (tokens_.size() < 300) {
                    tokens_.push_back(cur);
                } else {
                    tokens_[token_pos_++ % 300] = cur;
                }
            }
            cur.clear();
        }
    }

    void Save_(const Image_& image)
    {
        if (html_bytes_ + image.content_.size() > k_max_html || !saved_.insert(image.no_).second) {
            return;
        }
        html_bytes_ += image.content_.size();
        std::ofstream(dir_ / "html" / (std::to_string(image.no_) + ".html"), std::ios::binary) << image.content_;
        Event({"image", std::to_string(image.no_), image.who_, std::to_string(image.width_), image.scene_});
    }

    void CheckEcho_(const std::string& who, const std::string& text)
    {
        for (const std::string& word : watch_) {
            const size_t p = text.find(word);
            if (p != std::string::npos && ++echo_[command_ + who] <= 2 && ++echo_total_ <= 60) {
                Event({"echo", word, command_, who, text.substr(p > 90 ? p - 90 : 0, 220)});
            }
        }
    }

    std::filesystem::path dir_;
    std::string avatar_dir_, command_, user_command_, max_burst_command_, scene_;
    std::ofstream events_, log_, said_;
    std::unordered_set<std::string> elements_, said_seen_;
    std::unordered_set<uint64_t> saved_;
    std::unordered_map<std::string, uint32_t> similar_, kinds_, echo_;
    std::map<std::string, Image_> last_;
    std::vector<std::string> watch_, tokens_;
    uint64_t token_pos_{0}, image_no_{0}, messages_{0}, images_{0}, log_bytes_{0}, html_bytes_{0};
    uint32_t since_command_{0}, burst_{0}, max_burst_{0}, echo_total_{0}, matches_{0};
};

// 前 users 个是真人, 后面的是电脑。这几个字也是 app/trial.py 画头像用的, 要一致
inline std::string NameOf(const uint64_t pid, const uint64_t users)
{
    static const char* const names[] = {"小满", "阿树", "圆圆", "青禾", "木木", "夏至", "知了", "可可", "云朵", "石头"};
    return pid < users ? names[pid % std::size(names)] : "机器人" + std::to_string(pid - users + 1) + "号";
}

class Sender : public MsgSenderBase
{
  public:
    Sender(const uint64_t users, const std::optional<PlayerID> pid, const bool is_public) : users_(users), pid_(pid), is_public_(is_public) {}

    MsgSenderBase::MsgSenderGuard operator()() const override
    {
        MsgSenderBase::MsgSenderGuard guard(*this);
        if (is_public_ && pid_.has_value()) {
            guard << At(*pid_) << " ";
        }
        return guard;
    }

  private:
    void Flush(std::vector<MsgFragment>&& messages) const override
    {
        if (messages.empty()) {
            return;
        }
        Recorder& rec = Recorder::Get();
        const std::string who = !is_public_ ? "私" : pid_.has_value() ? "回群" : "群";
        std::string text;
        for (const MsgFragment& frag : messages) {
            text += std::visit(Overload{
                [&](const std::string& s) { return s; },
                [&](const At<PlayerID>& at) { return "@" + NameOf(at.id_.Get(), users_); },
                [&](const Name<PlayerID>& name) { return NameOf(name.id_.Get(), users_); },
                [&](const Image& image) { return rec.Html(who, "<img src=\"file:///" + image.path_ + "\">", 400); },
                [&](const Markdown& markdown) { return rec.Html(who, markdown.content_, markdown.width_); },
                [&](const auto&) -> std::string { throw std::runtime_error("user should not appear in game"); },
            }, frag);
        }
        rec.Message(is_public_ ? who : who + " " + NameOf(pid_->Get(), users_), text);
    }

    void SetMatch(std::weak_ptr<const Match>) override {}

    const uint64_t users_;
    const std::optional<PlayerID> pid_;
    const bool is_public_;
};

class MockMatch : public MatchBase
{
  public:
    MockMatch(const uint64_t player_num, const uint64_t users) : users_(users), group_(users, std::nullopt, true), eliminated_(player_num, false) {}

    MsgSenderBase& BoardcastMsgSender() override { return group_; }
    MsgSenderBase& GroupMsgSender() override { return group_; }
    MsgSenderBase& BoardcastAiInfoMsgSender() override { return EmptyMsgSender::Get(); }
    MsgSenderBase& TellMsgSender(const PlayerID pid) override { return private_.try_emplace(pid.Get(), users_, pid, false).first->second; }

    const char* PlayerName(const PlayerID& pid) override
    {
        thread_local static std::string str;
        str = NameOf(pid.Get(), users_);
        return str.c_str();
    }

    const char* PlayerAvatar(const PlayerID& pid, const int32_t size) override
    {
        thread_local static std::string str;
        if (pid.Get() >= users_) {
            return "";
        }
        const std::string px = std::to_string(size) + "px";
        str = "<img src=\"file:///" + Recorder::Get().AvatarDir() + std::to_string(pid.Get() % 10) + ".svg\" style=\"width:" + px + "; height:" + px +
            "; border-radius:50%; vertical-align: middle;\"/>";
        return str.c_str();
    }

    // 超时由驱动自己触发
    void StartTimer(const uint64_t, void*, void (*)(void*, uint64_t)) override {}
    void StopTimer() override {}

    void Eliminate(const PlayerID pid) override
    {
        if (!eliminated_[pid]) {
            eliminated_[pid] = true;
            Recorder::Get().Line("（" + NameOf(pid.Get(), users_) + " 淘汰）");
        }
    }

    void Hook(const PlayerID) override {}
    void Activate(const PlayerID) override {}

    bool IsInDeduction() const override
    {
        for (uint64_t i = 0; i < users_; ++i) {
            if (!eliminated_[i]) {
                return false;
            }
        }
        return users_ > 0;
    }

    uint64_t MatchId() const override
    {
        static uint64_t match_id = 0;
        return ++match_id;
    }

    const char* GameName() const override { return "试跑"; }

    bool IsEliminated(const PlayerID pid) const { return eliminated_[pid]; }

  private:
    const uint64_t users_;
    Sender group_;
    std::map<uint64_t, Sender> private_;
    std::vector<bool> eliminated_;
};

} // namespace trial
