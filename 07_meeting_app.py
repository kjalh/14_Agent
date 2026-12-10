import gradio as gr
import pandas as pd

import meeting_backend as mb


def _audio_to_path(audio):
    if isinstance(audio, str) and audio:
        return audio
    if isinstance(audio, dict):
        return str(audio.get("path") or audio.get("name") or "") or None
    if isinstance(audio, (list, tuple)) and audio and isinstance(audio[0], str):
        return audio[0]
    return None

def speaker_table():
    return pd.DataFrame([[i, n] for i, n in enumerate(mb.registered, 1)], columns=["번호", "이름"])

def speaker_action(action, name="", selected=None, new_name="", audio=None):
    try:
        path = _audio_to_path(audio)
        if action == "enroll":
            saved, sec = mb.enroll_speaker(name, path)
            msg = f"[완료] 등록됨: **{saved}** (유효 발화 {sec:.1f}초)"
        elif action == "revoice":
            saved, sec = mb.update_speaker(selected, path=path)
            msg = f"[완료] 음성 재등록: **{saved}** (유효 발화 {sec:.1f}초)"
        elif action == "rename":
            saved, _ = mb.update_speaker(selected, new_name=new_name)
            msg = f"[완료] 이름 변경: {selected} -> **{saved}**"
        else:
            mb.delete_speaker(selected)
            msg = f"[완료] 삭제됨: {selected}"
    except ValueError as e:
        msg = f"[오류] {e}"
    return msg, gr.update(choices=list(mb.registered), value=None), speaker_table()

def live_poll():
    return (mb.get_transcript(), mb.LIVE.status()) if mb.LIVE.running else (gr.update(), gr.update())

def live_stop():
    msg = mb.LIVE.stop()
    return mb.get_transcript(), msg, mb.make_minutes()

def run_file_ui(audio):
    yield from mb.run_file(_audio_to_path(audio))


with gr.Blocks(title="화자 인식 지능형 회의록") as demo:
    gr.Markdown("# 화자 인식 지능형 회의록")

    with gr.Tab("1. 화자 관리"):
        with gr.Row():
            with gr.Column():
                name_in = gr.Textbox(label="화자 이름", placeholder="예: 김사과")
                voice_in = gr.Audio(sources=["microphone", "upload"], type="filepath", label="등록 음성 (5~15초)")
                with gr.Row():
                    btn_enroll = gr.Button("신규 등록", variant="primary")
                    btn_revoice = gr.Button("선택 화자 음성 재등록")
            with gr.Column():
                sel = gr.Dropdown(label="등록된 화자 선택", choices=list(mb.registered), value=None)
                new_name_in = gr.Textbox(label="새 이름")
                with gr.Row():
                    btn_rename = gr.Button("이름 변경")
                    btn_delete = gr.Button("삭제", variant="stop")
                table = gr.Dataframe(value=speaker_table(), interactive=False, label="등록 목록")
        spk_msg = gr.Markdown()

        views = [spk_msg, sel, table]
        btn_enroll.click(lambda n, a: speaker_action("enroll", name=n, audio=a), [name_in, voice_in], views)
        btn_revoice.click(lambda s, a: speaker_action("revoice", selected=s, audio=a), [sel, voice_in], views)
        btn_rename.click(lambda s, nn: speaker_action("rename", selected=s, new_name=nn), [sel, new_name_in], views)
        btn_delete.click(lambda s: speaker_action("delete", selected=s), [sel], views)

    with gr.Tab("2. 실시간 회의"):
        with gr.Row():
            btn_start = gr.Button("회의 시작", variant="primary")
            btn_stop = gr.Button("회의 종료 및 회의록 생성", variant="stop")
        live_status = gr.Markdown("[대기] 녹음 대기 중")
        live_text = gr.Textbox(label="실시간 전사 ([시작 ~ 종료] 화자: 내용)", lines=16, autoscroll=True)
        live_minutes = gr.Markdown()

        btn_start.click(lambda: (mb.LIVE.start(), "", ""), None, [live_status, live_text, live_minutes])
        btn_stop.click(live_stop, None, [live_text, live_status, live_minutes])
        gr.Timer(1.0).tick(live_poll, None, [live_text, live_status])

    with gr.Tab("3. 파일 회의록"):
        file_in = gr.Audio(sources=["upload"], type="filepath", label="회의 녹음 파일 (wav/mp3 등)")
        btn_run = gr.Button("전사 시작", variant="primary")
        file_status = gr.Markdown()
        file_text = gr.Textbox(label="전사 결과 ([시작 ~ 종료] 화자: 내용)", lines=16, autoscroll=True)
        btn_sum = gr.Button("LLM 회의록 생성")
        file_minutes = gr.Markdown()

        btn_run.click(run_file_ui, [file_in], [file_text, file_status])
        btn_sum.click(mb.make_minutes, None, file_minutes)


if __name__ == "__main__":
    demo.queue().launch(server_name="127.0.0.1", server_port=7860)
